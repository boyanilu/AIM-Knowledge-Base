/** @vitest-environment jsdom */

import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";

import type { BackgroundJob, Source, VectorTableProgress } from "@/lib/types";
import messages from "@/messages/zh-CN.json";
import { TooltipProvider } from "@/components/ui/tooltip";
import { KnowledgeProvider } from "./knowledge-provider";
import { OctxImportProvider } from "./octx-import-provider";
import { OctxExportProvider } from "./octx-export-provider";
import { SourceCard } from "./source-card";
import { KnowledgeWorkspace, SourceRow } from "./knowledge-workspace";

const source: Source = {
  id: "source-1", name: "Reports", description: "", source_type: "document", connector_kind: "file_upload",
  status: "active", document_count: 2, chunk_count: 4, event_count: 5,
  created_at: "2026-10-09T00:00:00Z", updated_at: "2026-10-09T00:00:00Z",
};
const deletion: BackgroundJob = {
  id: "delete-1", type: "delete_source", status: "queued", source_id: source.id, document_id: null,
  progress: 0, attempts: 0, error: null, created_at: source.created_at, started_at: null, finished_at: null,
};
const tables: VectorTableProgress[] = [
  { kind: "entities", status: "deleted", deleted_rows: 5806, elapsed_ms: 6 },
  { kind: "events", status: "deleted", deleted_rows: 1794, elapsed_ms: 6 },
  { kind: "associations", status: "deleted", deleted_rows: 9907, elapsed_ms: 8 },
  { kind: "chunks", status: "deleted", deleted_rows: 456, elapsed_ms: 6 },
];

describe("source deletion management", () => {
  let root: Root;
  let container: HTMLDivElement;
  let current: Source;
  let job: BackgroundJob;
  let requests: string[];
  let notices: string[];
  let changes: number;

  beforeEach(() => {
    (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.useFakeTimers();
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    current = { ...source };
    job = { ...deletion };
    requests = [];
    notices = [];
    changes = 0;
    vi.spyOn(toast, "success").mockImplementation((message) => { notices.push(String(message)); return "notice"; });
    vi.spyOn(toast, "message").mockImplementation((message) => { notices.push(String(message)); return "notice"; });
    vi.stubGlobal("fetch", async (url: RequestInfo | URL, options?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      requests.push(`${options?.method ?? "GET"} ${path}`);
      if (options?.method === "DELETE") {
        job = { ...deletion };
        current = { ...source, status: "deleting", deletion_job: job };
        return Response.json(job, { status: 202 });
      }
      if (path === "/api/v1/jobs/delete-1") return Response.json(job);
      if (path === "/api/v1/sources") return Response.json(job.status === "succeeded" ? [] : [current]);
      throw new Error(`Unexpected request: ${path}`);
    });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  async function render(layout: "card" | "row" | "compact" = "card") {
    const changed = () => { changes += 1; };
    await act(async () => root.render(
      <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={messages}>
        <TooltipProvider><KnowledgeProvider><OctxImportProvider><OctxExportProvider>
          {layout === "card" ? <SourceCard source={current} onChanged={changed} />
            : layout === "row" ? <SourceRow source={current} first onChanged={changed} />
              : <KnowledgeWorkspace variant="compact" />}
        </OctxExportProvider></OctxImportProvider></KnowledgeProvider></TooltipProvider>
      </NextIntlClientProvider>,
    ));
  }

  async function click(label: string, parent: ParentNode = container) {
    const button = [...parent.querySelectorAll<HTMLButtonElement>("button")]
      .find((item) => item.getAttribute("aria-label") === label || item.textContent === label);
    expect(button, `button ${label}`).toBeDefined();
    await act(async () => button!.click());
  }

  it("keeps the card summary stable until the accepted deletion succeeds", async () => {
    current = { ...source, embedding_models: [{ model: "embed-a", dimensions: 2560 }] };
    await render();
    const actions = container.querySelector('button[aria-label="删除信源"]')!.parentElement!;
    await click("删除信源");
    const dialog = document.querySelector('[role="alertdialog"]')!;
    expect(dialog.textContent).toContain("全部快照");
    expect(dialog.textContent).toContain("历史对话会保留");
    await click("删除信源", dialog);
    // The refreshed source no longer has published model metadata.
    await render();
    expect(container.textContent).toContain("embed-a");
    expect(notices).not.toContain("信源已删除");
    expect(actions.querySelector('[role="status"]')?.textContent).toBe("正在删除…");
    expect(container.querySelector("ol")).toBeNull();
    expect(container.querySelector('a[href="/knowledge/source-1"]')).toBeNull();
    expect(container.querySelector<HTMLButtonElement>('button[aria-label="导出为 .octx"]')?.disabled ?? true).toBe(true);
    job = { ...deletion, status: "succeeded", progress: 1, finished_at: source.updated_at };
    await act(async () => vi.advanceTimersByTimeAsync(1100));
    expect(notices).toContain("信源已删除");
    expect(changes).toBeGreaterThan(0);
  });

  it.each(["card", "row", "compact"] as const)("retains paused deletion with manual continuation in %s", async (layout) => {
    job = { ...deletion, status: "paused", error: "Wait for manual recovery" };
    current = { ...source, status: "deleting", deletion_job: job };
    await render(layout);
    expect(container.textContent).toContain("等待手动继续");
    expect(container.querySelector('a[href="/knowledge/source-1"]')).toBeNull();
    await act(async () => vi.advanceTimersByTimeAsync(2100));
    expect(requests.filter((item) => item.startsWith("DELETE") || item.includes("/jobs/"))).toEqual([]);
    await click("继续删除");
    expect(requests.filter((item) => item.startsWith("DELETE"))).toEqual(["DELETE /api/v1/sources/source-1"]);
    expect(container.textContent).toContain("正在删除");
    expect(notices).not.toContain("信源已删除");
  });

  it("keeps failed deletion hidden and resumable after reloading the row", async () => {
    job = { ...deletion, status: "failed", error: "Storage unavailable" };
    current = { ...source, status: "delete_failed", deletion_job: job };
    await render("row");
    expect(container.querySelector('[role="status"]')?.textContent).toBe("删除失败");
    expect(container.querySelector('[role="status"]')?.getAttribute("title")).toBe("Storage unavailable");
    expect(container.querySelector('a[href="/knowledge/source-1"]')).toBeNull();
    await click("继续删除");
    expect(container.textContent).toContain("正在删除");
    expect(requests.filter((item) => item.startsWith("DELETE"))).toEqual(["DELETE /api/v1/sources/source-1"]);
  });

  it.each(["card", "row", "compact"] as const)("shows a single deletion status with the current stage on hover in %s", async (layout) => {
    job = { ...deletion, status: "running", progress: 0.65, stage: "image_vectors" };
    current = { ...source, status: "deleting", deletion_job: job };
    await render(layout);
    const status = container.querySelector('[role="status"][aria-label="信源删除进度"]');
    expect(status?.textContent).toBe("正在删除…");
    expect(status?.getAttribute("title")).toBe("清理图片向量");
    expect(container.querySelector('ol, [aria-current="step"], [role="progressbar"]')).toBeNull();
  });

  it("keeps vector receipts available during graph cleanup and summarizes them after deletion", async () => {
    const partial = tables.map((table, i): VectorTableProgress => i < 2 ? table
      : { ...table, status: "pending", deleted_rows: null, elapsed_ms: null });
    job = {
      ...deletion, status: "running", progress: 0.2, stage: "engine_data",
      started_at: new Date(Date.now() - 3000).toISOString(),
      deletion_progress: { partition: 1, partitions: [{ tables: partial, completed: false }] },
    };
    current = { ...source, status: "deleting", deletion_job: job };
    await render();
    expect(container.querySelector('[role="status"]')?.textContent).toBe("清理向量 2/4");
    const trigger = container.querySelector('button[aria-label="信源删除进度"]')!;
    const detail = () => document.querySelector('[role="dialog"][aria-label="信源删除进度"]')?.textContent;
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    await click("信源删除进度");
    expect(trigger.getAttribute("aria-expanded")).toBe("true");
    expect(detail()).toContain("向量表 2/4");
    await click("信源删除进度");
    expect(detail()).toBeUndefined();
    expect(trigger.getAttribute("aria-expanded")).toBe("false");
    await click("信源删除进度");
    await act(async () => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    });
    expect(detail()).toBeUndefined();
    await click("信源删除进度");
    expect(detail()).toContain("已用 3 秒");
    expect(detail()).toContain("7,600 条");
    expect(detail()).toContain("待确认");
    job = { ...job, deletion_progress: { partition: 1, partitions: [{ tables, completed: false }] } };
    await act(async () => vi.advanceTimersByTimeAsync(1100));
    // A stale source list can have the same numerical progress as a newer job poll.
    current = { ...current, deletion_job: { ...current.deletion_job! } };
    await render();
    expect(container.querySelector('[role="status"]')?.textContent).toBe("清理图谱");
    expect(detail()).toContain("向量表 4/4");
    expect(detail()).toContain("已用 4 秒");
    expect(detail()).toContain("17,963 条 · 26 毫秒");
    expect(detail()).toContain("事件与实体关联");
    expect(detail()).toContain("9,907 条");
    expect(detail()).not.toMatch(/%|待确认/);
    expect(container.querySelector('ol, [role="progressbar"]')).toBeNull();
    job = { ...job, stage: "image_vectors", progress: 0.65 };
    await act(async () => vi.advanceTimersByTimeAsync(1100));
    expect(container.querySelector('[role="status"]')?.textContent).toBe("清理图片向量");
    expect(detail()).toContain("向量表 4/4");
    job = { ...job, status: "succeeded", progress: 1, stage: "completed" };
    await act(async () => vi.advanceTimersByTimeAsync(1100));
    expect(toast.success).toHaveBeenCalledWith("信源已删除", { description: "向量清理共 17,963 条 · 26 毫秒" });
  });

  it("scopes skipped and unconfirmed counts to the active partition and keeps retry accessible", async () => {
    job = {
      ...deletion, status: "failed", error: "Storage unavailable", stage: "engine_data",
      deletion_progress: { partition: 2, partitions: [
        { tables, completed: true },
        { completed: false, tables: [
          { kind: "entities", status: "skipped", deleted_rows: null, elapsed_ms: null },
          { kind: "events", status: "deleted", deleted_rows: null, elapsed_ms: 2 },
          { kind: "chunks", status: "pending", deleted_rows: null, elapsed_ms: null },
        ] },
      ] },
    };
    current = { ...source, status: "delete_failed", deletion_job: job };
    await render("row");
    await click("信源删除进度");
    const detail = document.querySelector('[role="dialog"][aria-label="信源删除进度"]')?.textContent;
    expect(detail).toContain("Storage unavailable");
    expect(detail).toContain("分区 2/2");
    expect(detail).toContain("向量表 2/3");
    expect(detail).toContain("表不存在，已跳过");
    expect(detail).not.toMatch(/0 条|17,963/);
    await click("继续删除");
    expect(requests).toContain("DELETE /api/v1/sources/source-1");
  });
});
