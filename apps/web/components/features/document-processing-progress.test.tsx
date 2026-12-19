/** @vitest-environment jsdom */

import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { beginDocumentMutation, deriveDocumentActivity } from "@/lib/document-activity";
import type { BackgroundJob, Doc, Source } from "@/lib/types";
import zh from "@/messages/zh-CN.json";
import en from "@/messages/en-US.json";
import { DocumentList } from "./document-list";
import { DocumentDetailContent } from "./detail-panel";
import { OctxExportProvider } from "./octx-export-provider";
import { useSourceContent } from "./use-source-content";

const base: Doc = {
  id: "doc-1", source_id: "source-1", filename: "report.pdf",
  content_type: "application/pdf", size_bytes: 123, status: "extracting", has_publication: false,
  chunk_count: 20, event_count: 0, progress: 52, token_usage: 0, error: null,
  original_file_available: false,
  processing_stage: "extracting", processed_chunks: 8, total_chunks: 20,
  created_at: "2026-10-07T00:00:00Z", updated_at: "2026-10-07T00:00:00Z",
};

const images: Doc = {
  ...base, has_publication: true, progress: 97, processing_stage: "image_indexing", processed_chunks: 20,
  processed_images: 64, total_images: 99, reused_images: 40, failed_images: 0,
};

const source: Source = {
  id: "source-1", name: "Reports", description: "", source_type: "document",
  connector_kind: "file_upload", status: "active", document_count: 1,
  chunk_count: 20, event_count: 0, created_at: base.created_at, updated_at: base.updated_at,
};

function provider(children: React.ReactNode, locale: "zh-CN" | "en-US" = "zh-CN") {
  return <NextIntlClientProvider locale={locale} timeZone="UTC" messages={locale === "zh-CN" ? zh : en}>
    {children}
  </NextIntlClientProvider>;
}

function list(doc: Doc, variant: "normal" | "compact" = "normal", locale: "zh-CN" | "en-US" = "zh-CN", resume = false) {
  const container = document.createElement("div");
  const activity = deriveDocumentActivity(doc, resume ? beginDocumentMutation(doc, "resume") : undefined);
  container.innerHTML = renderToStaticMarkup(provider(
    <OctxExportProvider>
      <DocumentList sourceId="source-1" sourceName="Reports" documents={[doc]}
        activities={{ [doc.id]: activity }} onAction={async () => true} variant={variant} />
    </OctxExportProvider>, locale,
  ));
  return container;
}

describe("document processing in existing list layouts", () => {
  it.each(["normal", "compact"] as const)("shows only recorded model names in %s rows", (variant) => {
    const partial = { ...base, has_publication: true, embedding_model: { model: "embed-small", dimensions: 2048 } };
    expect(list(partial, variant).querySelector('[title="向量模型：embed-small (2048维)"]')).not.toBeNull();
    expect(list(base, variant).textContent).not.toMatch(/抽取模型|向量模型/);
    const complete = { ...partial, extraction_model: { model: "extract-small" } };
    expect(list(complete, variant, "en-US").textContent).toContain(
      "Extraction model: extract-small · Embedding model: embed-small (2048 dimensions)",
    );
  });

  it.each(["normal", "compact"] as const)("shows the extraction percentage from chunk counts in %s rows", (variant) => {
    const view = list({ ...base, processed_chunks: 13, total_chunks: 30 }, variant);
    expect(view.querySelector('[data-subtask="extract"]')?.textContent).toContain("43.3%");
    expect(view.textContent).toContain("已处理 13 / 30 个分块");
    expect(view.textContent).not.toContain("抽取中");
    expect(view.textContent).not.toContain("52%");
    const bar = view.querySelector('[role="progressbar"]');
    expect(bar?.getAttribute("aria-label")).toBe("事件和实体抽取进度");
    expect(bar?.getAttribute("aria-valuenow")).toBe("13");
    expect(bar?.getAttribute("aria-valuemax")).toBe("30");
    expect(bar?.getAttribute("aria-valuetext")).toContain("43.3%");
  });

  it.each(["normal", "compact"] as const)("shows verified image progress in %s rows, including reused images once", (variant) => {
    const view = list(images, variant);
    expect(Array.from(view.querySelectorAll("[data-subtask]"), (item) => item.getAttribute("data-subtask-status")))
      .toEqual(["done", "done", "done", "done", "active"]);
    expect(view.querySelector('[aria-current="step"]')?.textContent).toContain("图片向量化 64.6%");
    expect(view.textContent).toContain("正文可检索，图片索引未完成");
    expect(view.textContent).not.toMatch(/已处理|就绪|97%|100%/);
    expect(view.querySelector('button[title="暂停图片向量化"]')).not.toBeNull();
    const bar = view.querySelector('[role="progressbar"]');
    expect(bar?.getAttribute("aria-label")).toBe("图片向量化进度");
    expect(bar?.getAttribute("aria-valuenow")).toBe("64");
    expect(bar?.getAttribute("aria-valuemax")).toBe("99");
    expect(bar?.getAttribute("aria-valuetext")).toBe("64.6% · 已核验 64 / 99 张图片 · 其中复用 40 张 · 剩余 35 张");
  });

  it("distinguishes a pending scan from zero eligible images and invalid counts", () => {
    const scanning = list({ ...images, processed_images: null, total_images: null });
    expect(scanning.textContent).toContain("正在扫描图片");
    const filtered = list({ ...images, processed_images: 0, total_images: 0, reused_images: 0 });
    expect(filtered.textContent).toContain("没有需要向量化的图片");
    for (const view of [scanning, filtered, list({ ...images, processed_images: 100 })]) {
      expect(view.textContent).not.toMatch(/%|已核验|已处理|就绪/);
      expect(view.querySelector('[role="progressbar"]')).toBeNull();
    }
  });

  it.each([
    ["paused", "继续图片向量化"], ["failed", "从保存的断点继续处理"],
  ] as const)("retains the image checkpoint and offers image recovery when %s", (status, action) => {
    const view = list({ ...images, status, failed_images: 1 });
    expect(view.querySelector('[data-subtask="imageEmbed"]')?.getAttribute("data-subtask-status")).toBe(status);
    expect(view.textContent).toContain("64.6%");
    expect(view.textContent).toContain("已核验 64 / 99 张图片 · 其中复用 40 张 · 失败 1 张 · 剩余 34 张");
    expect(view.textContent).toContain(status === "paused" ? "待继续图片向量化" : "正文可检索，图片索引未完成");
    expect(view.querySelector(`button[title="${action}"]`)).not.toBeNull();
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });

  it("separates a batch error from a confirmed per-image failure", () => {
    const doc: Doc = { ...images, status: "failed", processed_images: 4, total_images: 5, reused_images: 4 };
    const batch = list(doc);
    expect(batch.textContent).toContain("已核验 4 / 5 张图片 · 其中复用 4 张 · 剩余 1 张");
    expect(batch.textContent).not.toContain("失败 0 张");
    const single = list({ ...doc, failed_images: 1 });
    expect(single.textContent).toContain("失败 1 张");
    expect(single.textContent).not.toContain("剩余");
    for (const patch of [{ total_images: null }, { processed_images: 5 }, { failed_images: null }]) {
      expect(list({ ...doc, ...patch }).textContent).not.toMatch(/失败 0 张|剩余|100%/);
    }
  });

  it("retains the extraction fraction at the manual restart gate without an active spinner", () => {
    const view = list({ ...base, status: "paused", progress: 43, processed_chunks: 1, total_chunks: 3 });
    const step = view.querySelector('[data-subtask="extract"]');
    expect(step?.getAttribute("data-subtask-status")).toBe("paused");
    expect(step?.textContent).toContain("33.3%");
    expect(view.textContent).toContain("已处理 1 / 3 个分块");
    expect(view.querySelector('[aria-current="step"], [role="progressbar"]')).toBeNull();
  });

  // The backend now publishes 0/N as soon as extraction starts and then every
  // checkpointed chunk, so small documents (under the engine's 10-chunk report
  // interval) still show real progress.
  it.each([
    [0, 20, "已处理 0 / 20 个分块"],
    [2, 3, "已处理 2 / 3 个分块"],
  ] as const)("shows the extraction bar at %i of %i chunks", (completed, total, label) => {
    const view = list({ ...base, processed_chunks: completed, total_chunks: total });
    expect(view.textContent).toContain(label);
    expect(view.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("active");
    const bar = view.querySelector('[role="progressbar"]');
    expect(bar?.getAttribute("aria-valuenow")).toBe(String(completed));
    expect(bar?.getAttribute("aria-valuemax")).toBe(String(total));
  });

  it("keeps extraction active without a bar until its chunk total is known", () => {
    const view = list({ ...base, processed_chunks: null, total_chunks: null });
    expect(view.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
    expect(view.textContent).not.toContain("已处理");
  });

  it.each([
    ["parsing", "loading", "parse", "文档解析", "解析文档"],
    ["chunking", "loading", "chunkEmbed", "分块向量嵌入", "划分分块"],
    ["indexing", "loading", "chunkEmbed", "分块向量嵌入", "生成分块向量"],
    ["waiting_extraction", "extracting", "extract", "事件和实体抽取", "等待抽取"],
    ["finalizing", "extracting", "entityEmbed", "实体向量嵌入", "整理并保存结果"],
  ] as const)("shows only the active subtask for %s in both list layouts", (stage, status, subtask, label, formerBadgeLabel) => {
    for (const variant of ["normal", "compact"] as const) {
      const view = list({ ...base, status, processing_stage: stage, processed_chunks: 20 }, variant);
      expect(view.querySelector(`[data-subtask="${subtask}"]`)?.getAttribute("data-subtask-status")).toBe("active");
      expect(view.textContent).toContain(label);
      expect(view.textContent).not.toContain(formerBadgeLabel);
      expect(view.textContent).not.toContain("已处理");
      expect(view.querySelector('[aria-valuenow]')).toBeNull();
    }
  });

  it.each([
    ["queued", "等待处理"],
    ["waiting_retry", "等待后台重试"],
  ] as const)("keeps the overall waiting badge for %s", (stage, label) => {
    for (const variant of ["normal", "compact"] as const) {
      const view = list({ ...base, status: "pending", processing_stage: stage, processed_chunks: 20 }, variant);
      expect(view.textContent).toContain(label);
      expect(Array.from(view.querySelectorAll("[data-subtask]")).map((item) => item.getAttribute("data-subtask-status")))
        .toEqual(["pending", "pending", "pending", "pending", "pending"]);
      expect(view.textContent).not.toContain("已处理");
      expect(view.querySelector('[aria-valuenow]')).toBeNull();
    }
  });

  it("treats all chunks as awaiting persistence, never as a finished document", () => {
    const view = list({ ...base, processed_chunks: 20 });
    expect(view.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(view.textContent).toContain("实体向量嵌入");
    expect(view.textContent).not.toContain("整理并保存结果");
    expect(view.textContent).not.toContain("就绪");
    expect(view.querySelector('[aria-valuenow]')).toBeNull();
  });

  it.each(["paused", "failed", "ready"] as const)("keeps %s authoritative over a stale processing stage", (status) => {
    const view = list({ ...base, status, processing_stage: "finalizing", processed_chunks: 20 });
    expect(view.textContent).toContain({ paused: "已暂停", failed: "失败", ready: "就绪" }[status]);
    expect(view.textContent).not.toContain("整理并保存结果");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });

  it.each(["normal", "compact"] as const)("keeps old published exports available in %s rows", (variant) => {
    for (const status of ["paused", "failed", "extracting"] as const) {
      const view = list({ ...base, status, has_publication: true, event_count: 4 }, variant);
      const exportButton = view.querySelector<HTMLButtonElement>('button[title="导出此文档为 .octx"]');
      expect(exportButton).not.toBeNull();
      expect(exportButton?.disabled).toBe(false);
      if (variant === "normal") expect(view.textContent).toContain("20 块 / 4 事件");
    }
  });

  it("allows exporting the published version while a resume mutation is pending", () => {
    const view = list({ ...base, status: "paused", has_publication: true }, "normal", "zh-CN", true);
    expect(view.querySelector<HTMLButtonElement>('button[title="导出此文档为 .octx"]')?.disabled).toBe(false);
  });

  it("does not offer export for an unpublished candidate", () => {
    expect(list({ ...base, has_publication: false }).querySelector('button[title="导出此文档为 .octx"]')).toBeNull();
  });

  it("keeps local resume feedback ahead of stale saved progress", () => {
    const view = list({ ...base, status: "paused", processed_chunks: 20 }, "normal", "zh-CN", true);
    expect(view.textContent).toContain("正在继续");
    expect(view.textContent).not.toContain("整理并保存结果");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });

  it.each(["paused", "failed"] as const)("retains the final reported count when saving ends as %s", (status) => {
    const view = list({ ...base, status, processing_stage: "finalizing", processed_chunks: 20 });
    expect(view.textContent).toContain("已处理 20 / 20 个分块");
    expect(view.textContent).toContain(status === "paused" ? "已暂停" : "失败");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });

  it.each([
    { processing_stage: undefined, processed_chunks: undefined, total_chunks: undefined },
    { processing_stage: "future_stage", processed_chunks: 8, total_chunks: 20 },
    { processed_chunks: null, total_chunks: 20 },
    { processed_chunks: 0, total_chunks: 0 },
    { processed_chunks: -1, total_chunks: 20 },
    { processed_chunks: 21, total_chunks: 20 },
  ])("does not invent chunk counts or use legacy percentages for incomplete data %j", (patch) => {
    const view = list({ ...base, ...patch });
    const processingStage = "processing_stage" in patch ? patch.processing_stage : base.processing_stage;
    if (processingStage === "extracting") {
      expect(view.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("active");
      expect(view.textContent).not.toContain("抽取中");
    } else {
      expect(view.textContent).toContain("抽取中");
    }
    expect(view.textContent).not.toContain("%");
    expect(view.textContent).not.toContain("已处理");
    expect(view.querySelector('[aria-valuenow]')).toBeNull();
  });

  it("renders equivalent English subtask and count information", () => {
    expect(list(base, "normal", "en-US").textContent).toContain("Processed 8 / 20 chunks");
    const imageView = list(images, "compact", "en-US");
    expect(imageView.textContent).toContain("Image Embedding");
    expect(imageView.textContent).toContain("Verified 64 / 99 images · 40 reused · 35 remaining");
    const finalizingView = list({ ...base, processing_stage: "finalizing" }, "compact", "en-US");
    expect(finalizingView.textContent).toContain("Entity Embedding");
    expect(finalizingView.textContent).not.toContain("Organizing and saving results");
  });

  it("shows completed, active, and pending subtasks, with a bar only for measurable work", () => {
    const parsingView = list({ ...base, status: "loading", processing_stage: "parsing", processed_chunks: null });
    expect(parsingView.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(parsingView.querySelector('[data-subtask="chunkEmbed"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(parsingView.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(parsingView.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(parsingView.querySelector('[role="progressbar"]')).toBeNull();

    const indexingView = list({ ...base, status: "loading", processing_stage: "indexing", processed_chunks: null });
    expect(indexingView.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(indexingView.querySelector('[data-subtask="chunkEmbed"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(indexingView.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(indexingView.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(indexingView.querySelector('[role="progressbar"]')).toBeNull();

    const extractingView = list(base);
    expect(extractingView.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(extractingView.querySelector('[data-subtask="chunkEmbed"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(extractingView.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(extractingView.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(extractingView.querySelector('[role="progressbar"]')).not.toBeNull();
    expect(extractingView.querySelector('[aria-valuenow]')).not.toBeNull();

    // All chunks reported but not yet published: the engine has moved on to
    // persisting events/entities, so entity embedding becomes the active step.
    // No real progress is known for it, so no bar renders.
    const finalizingView = list({ ...base, processed_chunks: 20 });
    expect(finalizingView.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(finalizingView.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(finalizingView.querySelector('[role="progressbar"]')).toBeNull();

    const pausedView = list({ ...base, status: "paused", processing_stage: "extracting" });
    expect(pausedView.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(pausedView.querySelector('[data-subtask="chunkEmbed"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(pausedView.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("paused");
    expect(pausedView.querySelector('[data-subtask="entityEmbed"]')?.getAttribute("data-subtask-status")).toBe("pending");
    expect(pausedView.querySelector('[role="progressbar"]')).toBeNull();

    const readyView = list({ ...base, status: "ready", processing_stage: "ready" });
    expect(readyView.querySelector('[data-subtask]')).toBeNull();
  });

  it("keeps chunking inside the chunk embedding subtask, not parsing", () => {
    const view = list({ ...base, status: "loading", processing_stage: "chunking", processed_chunks: null });
    expect(view.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(view.querySelector('[data-subtask="chunkEmbed"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(view.textContent).toContain("分块向量嵌入");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });

  it.each(["failed", "paused"] as const)("does not blame parsing when %s before it started", (status) => {
    const view = list({ ...base, status, processing_stage: "queued", processed_chunks: null });
    expect(view.querySelector('[data-subtask]')).toBeNull();
    expect(view.textContent).not.toContain("文档解析");
  });

  it("announces each subtask status to assistive technology", () => {
    const view = list({ ...base, status: "loading", processing_stage: "indexing", processed_chunks: null });
    expect(Array.from(view.querySelectorAll('[data-subtask]')).map((item) => item.textContent)).toEqual([
      "文档解析已完成",
      "分块向量嵌入进行中",
      "事件和实体抽取未开始",
      "实体向量嵌入未开始",
      "图片向量化未开始",
    ]);
    expect(view.querySelector("ol")?.getAttribute("role")).toBe("list");
    expect(view.querySelector('[role="progressbar"]')).toBeNull();
  });
});

describe("live document details", () => {
  let root: Root;
  let container: HTMLDivElement;

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.useFakeTimers();
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ status: 404, ok: false }));
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function render(documentId = "doc-1") {
    await act(async () => root.render(provider(<DocumentDetailContent sourceId="source-1" documentId={documentId} />)));
  }

  it.each(["paused", "failed", "extracting"] as const)("shows the published body while the candidate is %s", async (status) => {
    vi.spyOn(api, "getDocument").mockResolvedValue({ ...base, status, has_publication: true });
    const fetchBody = vi.mocked(fetch).mockResolvedValue({
      status: 200, ok: true, text: async () => "the retained published text",
    } as Response);
    await render();
    expect(fetchBody).toHaveBeenCalledWith(expect.stringContaining("/parsed"), expect.any(Object));
    expect(container.textContent).toContain("the retained published text");
    expect(container.querySelector('[role="tab"][data-state="active"]')?.textContent).toBe("解析内容");
  });

  it("refreshes a published body when publication changes without changing its boolean", async () => {
    vi.spyOn(api, "getDocument")
      .mockResolvedValueOnce({ ...base, has_publication: true })
      .mockResolvedValue({ ...base, has_publication: true, updated_at: "2026-10-07T00:01:00Z" });
    vi.mocked(fetch)
      .mockResolvedValueOnce({ status: 200, ok: true, text: async () => "first publication" } as Response)
      .mockResolvedValue({ status: 200, ok: true, text: async () => "replacement publication" } as Response);
    await render();
    expect(container.textContent).toContain("first publication");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("replacement publication");
    expect(container.textContent).not.toContain("first publication");
  });

  it("polls through publication and final image verification and stops only on ready", async () => {
    const read = vi.spyOn(api, "getDocument")
      .mockResolvedValueOnce(base)
      .mockResolvedValueOnce({ ...base, processed_chunks: 15 })
      .mockResolvedValueOnce({ ...base, processed_chunks: 20, processing_stage: "finalizing" })
      .mockResolvedValueOnce(images)
      .mockResolvedValueOnce({ ...images, processed_images: 99, progress: 99 })
      .mockResolvedValue({ ...images, status: "ready", processed_images: 99, progress: 100, processing_stage: "ready" });
    await render();
    expect(container.textContent).toContain("已处理 8 / 20 个分块");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已处理 15 / 20 个分块");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("正在检查处理结果并保存，完成后即可检索");
    expect(container.querySelector('[aria-valuenow]')).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("64.6%");
    expect(container.textContent).toContain("正文可检索");
    expect(container.textContent).not.toContain("就绪");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已核验 99 / 99 张图片");
    expect(container.textContent).toContain("正在核对图片索引");
    expect(container.textContent).not.toMatch(/就绪|100%/);
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("就绪");
    expect(container.textContent).not.toContain("正在检查处理结果并保存");
    expect(container.textContent).not.toContain("%");
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    expect(read).toHaveBeenCalledTimes(6);
  });

  it("shows only the active subtask while processing in document details", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue({
      ...base,
      status: "loading",
      processing_stage: "parsing",
      processed_chunks: null,
      total_chunks: null,
    });
    await render();
    expect(container.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(container.textContent).toContain("文档解析");
    expect(container.textContent).not.toContain("解析文档");
  });

  it("never applies a previous document's delayed response after switching selection", async () => {
    let release!: (doc: Doc) => void;
    vi.spyOn(api, "getDocument").mockImplementation((_source, id) => id === "doc-1"
      ? new Promise((resolve) => { release = resolve; })
      : Promise.resolve({ ...base, id, filename: "second.pdf", processed_chunks: 3 }));
    await render();
    await render("doc-2");
    expect(container.textContent).toContain("second.pdf");
    await act(async () => release(base));
    expect(container.textContent).toContain("second.pdf");
    expect(container.textContent).not.toContain("report.pdf");
    expect(container.textContent).toContain("已处理 3 / 20 个分块");
  });

  it("shows the five deletion stages from the document's deletion job", async () => {
    vi.spyOn(api, "getDocument").mockResolvedValue({
      ...base, status: "deleting", processing_stage: null, processed_chunks: 0,
      deletion_job: {
        id: "job-delete-1", type: "delete_document", status: "running",
        source_id: "source-1", document_id: "doc-1", progress: 0.75, stage: "files",
        attempts: 1, error: null,
        created_at: base.created_at, started_at: base.created_at, finished_at: null,
      },
    });
    await render();
    expect(container.querySelectorAll('ol[aria-label="文档删除进度"] li')).toHaveLength(5);
    expect(container.textContent).toContain("正在清理本地文件");
    expect(container.querySelector('[aria-current="step"]')?.textContent).toContain("正在清理本地文件");
    expect(container.querySelector('[role="progressbar"]')).toBeNull();
  });

  it("refreshes a paused document on focus and resumes live updates", async () => {
    vi.spyOn(api, "getDocument")
      .mockResolvedValueOnce({ ...base, status: "paused" })
      .mockResolvedValueOnce({ ...base, processed_chunks: 1 })
      .mockResolvedValue({ ...base, processed_chunks: 2 });
    await render();
    expect(container.textContent).toContain("已暂停");
    await act(async () => window.dispatchEvent(new Event("focus")));
    expect(container.textContent).toContain("已处理 1 / 20 个分块");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已处理 2 / 20 个分块");
  });

  it("wakes paused details after resume in the source controls without waiting for focus", async () => {
    let current: Doc = { ...base, status: "paused" };
    vi.spyOn(api, "getSource").mockResolvedValue(source);
    vi.spyOn(api, "listDocuments").mockImplementation(async () => [current]);
    vi.spyOn(api, "getDocument").mockImplementation(async () => current);
    vi.spyOn(api, "resumeDocument").mockImplementation(async () => {
      current = { ...base, processing_stage: "waiting_extraction", processed_chunks: 0 };
      return {
        id: "job-1", type: "process_document", status: "running", source_id: "source-1",
        document_id: "doc-1", progress: 0, attempts: 1, error: null,
        created_at: base.created_at, started_at: base.created_at, finished_at: null,
      };
    });
    function SourceControls() {
      const { documents, mutateDocument } = useSourceContent("source-1");
      return <>
        <button onClick={() => documents?.[0] && void mutateDocument(documents[0], "resume")}>Resume</button>
        <DocumentDetailContent sourceId="source-1" documentId="doc-1" />
      </>;
    }
    await act(async () => root.render(provider(<SourceControls />)));
    expect(container.textContent).toContain("已暂停");
    await act(async () => container.querySelector("button")!.click());
    expect(container.querySelector('[data-subtask="extract"]')?.getAttribute("data-subtask-status")).toBe("active");
    expect(container.textContent).toContain("事件和实体抽取");
    expect(container.textContent).not.toContain("等待抽取");
    expect(container.textContent).not.toContain("已暂停");
  });

  it("retries failed images using the document job and keeps polling the list until ready", async () => {
    const job: BackgroundJob = {
      id: "job-1", type: "process_document", status: "queued", source_id: source.id,
      document_id: images.id, progress: 0.97, attempts: 1, error: "retry later",
      created_at: base.created_at, started_at: base.created_at, finished_at: null,
    };
    vi.spyOn(api, "getSource").mockResolvedValue(source);
    const listDocuments = vi.spyOn(api, "listDocuments")
      .mockResolvedValueOnce([{ ...images, status: "failed", failed_images: 1 }])
      .mockResolvedValueOnce([{ ...images, status: "pending" }])
      .mockResolvedValueOnce([{ ...images, processed_images: 99, progress: 99 }])
      .mockResolvedValue([{ ...images, status: "ready", progress: 100, processing_stage: "ready" }]);
    const retry = vi.spyOn(api, "reprocessDocument").mockResolvedValue(job);
    vi.spyOn(api, "getJob").mockResolvedValue({ ...job, status: "succeeded", progress: 1, error: null });
    function SourceList() {
      const state = useSourceContent(source.id);
      return <DocumentList sourceId={source.id} sourceName={source.name} documents={state.documents ?? []}
        activities={state.documentActivities} onAction={state.mutateDocument} />;
    }
    await act(async () => root.render(provider(<OctxExportProvider><SourceList /></OctxExportProvider>)));
    await act(async () => container.querySelector<HTMLButtonElement>('button[aria-label="重新处理"]')!.click());
    expect(retry).toHaveBeenCalledExactlyOnceWith(source.id, images.id, { retry_images_only: true });
    expect(container.textContent).toContain("等待后台重试");
    expect(container.textContent).toContain("64.6%");
    expect(container.querySelector('[data-subtask="parse"]')?.getAttribute("data-subtask-status")).toBe("done");
    expect(container.querySelector('[data-subtask="imageEmbed"]')?.getAttribute("data-subtask-status")).toBe("waiting");
    expect(container.querySelector<HTMLButtonElement>('button[title="暂停图片向量化"]')?.disabled).toBe(false);
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(container.textContent).toContain("正在核对图片索引");
    expect(container.textContent).not.toContain("就绪");
    await act(async () => vi.advanceTimersByTimeAsync(1_000));
    expect(container.textContent).toContain("就绪");
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    expect(listDocuments).toHaveBeenCalledTimes(4);
  });

  it("keeps the last snapshot on a transient poll failure and recovers on the next poll", async () => {
    vi.spyOn(api, "getDocument")
      .mockResolvedValueOnce(base)
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ ...base, processed_chunks: 16 });
    await render();
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已处理 8 / 20 个分块");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已处理 16 / 20 个分块");
  });

  it("does not overlap polls while the document request is still pending", async () => {
    let release!: (doc: Doc) => void;
    const request = vi.spyOn(api, "getDocument").mockResolvedValueOnce(base)
      .mockImplementationOnce(() => new Promise((resolve) => { release = resolve; }))
      .mockResolvedValue({ ...base, processed_chunks: 18 });
    await render();
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    await act(async () => vi.advanceTimersByTimeAsync(12_000));
    expect(request).toHaveBeenCalledTimes(2);
    expect(container.textContent).toContain("已处理 8 / 20 个分块");
    await act(async () => release({ ...base, processed_chunks: 12 }));
    expect(container.textContent).toContain("已处理 12 / 20 个分块");
    await act(async () => vi.advanceTimersByTimeAsync(4_000));
    expect(container.textContent).toContain("已处理 18 / 20 个分块");
  });

  it("suspends requests in a hidden tab and refreshes when visible again", async () => {
    let hidden = false;
    vi.spyOn(document, "hidden", "get").mockImplementation(() => hidden);
    const request = vi.spyOn(api, "getDocument").mockResolvedValueOnce(base)
      .mockResolvedValue({ ...base, processed_chunks: 17 });
    await render();
    hidden = true;
    await act(async () => vi.advanceTimersByTimeAsync(8_000));
    expect(request).toHaveBeenCalledTimes(1);
    hidden = false;
    await act(async () => document.dispatchEvent(new Event("visibilitychange")));
    expect(container.textContent).toContain("已处理 17 / 20 个分块");
  });
});
