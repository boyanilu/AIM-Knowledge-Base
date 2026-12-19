/** @vitest-environment jsdom */

import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { toast } from "sonner";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { Doc, Source } from "@/lib/types";
import zh from "@/messages/zh-CN.json";
import { DocumentList } from "./document-list";
import { OctxExportProvider } from "./octx-export-provider";
import { useSourceContent } from "./use-source-content";

const paused: Doc = {
  id: "doc-1", source_id: "source-1", filename: "report.md", content_type: "text/markdown",
  size_bytes: 123, status: "paused", has_publication: true, chunk_count: 20, event_count: 4,
  progress: 52, token_usage: 100, error: null, original_file_available: true,
  processing_stage: "waiting_confirmation", processed_chunks: 8, total_chunks: 20,
  created_at: "2026-10-07T00:00:00Z", updated_at: "2026-10-07T00:00:00Z",
};
const imageFailure: Doc = {
  ...paused, status: "failed", processing_stage: "image_indexing", progress: 98,
  processed_images: 4, total_images: 5, failed_images: 1, error: "缺少图片",
};
const source: Source = {
  id: "source-1", name: "Reports", description: "", source_type: "document", connector_kind: "file_upload",
  status: "active", document_count: 1, chunk_count: 20, event_count: 4,
  created_at: paused.created_at, updated_at: paused.updated_at,
};

function Controls({ variant }: { variant: "normal" | "compact" }) {
  const { documents, documentActivities, mutateDocument } = useSourceContent("source-1");
  return <DocumentList sourceId="source-1" sourceName="Reports" documents={documents ?? []}
    activities={documentActivities} onAction={mutateDocument} variant={variant} />;
}

describe("document restart confirmation", () => {
  let root: Root;
  let container: HTMLDivElement;
  let current: Doc;
  let posts: string[];
  let replacementBodies: unknown[];
  let targetChanges: boolean;
  let missingOriginal: boolean;
  let cannotResume: boolean;

  function json(value: unknown, status = 200) {
    return new Response(JSON.stringify(value), { status, headers: { "Content-Type": "application/json" } });
  }

  function challenge(token: string, reason = "resume_configuration_changed") {
    return json({ error: {
      code: "document_restart_required", message: "Confirm processing again",
      restart_reason: reason, confirmation_token: token,
    } }, 409);
  }

  beforeEach(() => {
    (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
    vi.useFakeTimers();
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    current = { ...paused };
    posts = [];
    replacementBodies = [];
    targetChanges = false;
    missingOriginal = false;
    cannotResume = false;
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    vi.stubGlobal("fetch", async (url: RequestInfo | URL, options?: RequestInit) => {
      const path = new URL(String(url)).pathname;
      if (options?.method === "POST") {
        posts.push(path);
        if (path.endsWith("/resume")) return challenge("nonce-a");
        if (path.endsWith("/reprocess")) {
          const body = options.body ? JSON.parse(String(options.body)) : undefined;
          replacementBodies.push(body);
          if ((body?.retry_images_only || body?.retry_from_checkpoint) && current.status !== "failed") {
            return json({ error: { code: "conflict", message: "Document already completed" } }, 409);
          }
          if (body?.retry_from_checkpoint && cannotResume) {
            current = { ...current, status: "paused", processing_stage: "waiting_confirmation" };
            return challenge("nonce-a", "operation_not_retryable");
          }
          if (body?.restart_from_original) {
            if (missingOriginal) return json({ error: {
              code: "document_restart_required", restart_reason: "resume_input_unavailable", message: "No file",
            } }, 409);
            if (!body.confirmation_token) return challenge("nonce-a",
              current.processing_stage === "image_indexing" ? "image_reprocessing_requested" : "document_reprocessing_requested",
            );
          }
          if (targetChanges && body?.confirmation_token === "nonce-a") return challenge("nonce-b", "confirmation_target_changed");
          current = { ...paused, status: "pending", processing_stage: "queued", progress: 0 };
          return json({
            id: "replacement", type: "process_document", status: "queued", source_id: source.id,
            document_id: paused.id, progress: 0, attempts: 0, error: null,
            created_at: paused.created_at, started_at: null, finished_at: null,
          });
        }
      }
      if (path.endsWith("/documents")) return json([current]);
      if (path.endsWith("/documents/doc-1")) return json(current);
      if (path.endsWith("/sources/source-1")) return json(source);
      throw new Error(`Unexpected request: ${path}`);
    });
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  async function render(variant: "normal" | "compact" = "normal") {
    await act(async () => root.render(
      <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={zh}>
        <OctxExportProvider><Controls variant={variant} /></OctxExportProvider>
      </NextIntlClientProvider>,
    ));
  }

  async function resume() {
    await act(async () => container.querySelector<HTMLButtonElement>('button[title="继续抽取"]')!.click());
  }

  async function clickDialogButton(label: string) {
    const dialog = document.querySelector('[role="alertdialog"]');
    const button = [...(dialog?.querySelectorAll("button") ?? [])].find((item) => item.textContent === label);
    expect(button).toBeDefined();
    await act(async () => button!.click());
  }

  it.each(["normal", "compact"] as const)("cancels without a replacement in the %s list", async (variant) => {
    await render(variant);
    await resume();
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain("已发布版本");
    expect(replacementBodies).toEqual([]);
    await clickDialogButton("取消");
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(posts).toEqual(["/api/v1/sources/source-1/documents/doc-1/resume"]);
    expect(container.textContent).toContain("已暂停");
    expect(container.querySelector<HTMLButtonElement>('button[title="导出此文档为 .octx"]')?.disabled).toBe(false);
  });

  it("confirms the exact target through the existing source controller", async () => {
    await render();
    await resume();
    expect(document.querySelector('[role="alertdialog"]')).not.toBeNull();
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([{ confirmation_token: "nonce-a" }]);
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(container.textContent).toContain("等待处理");
  });

  it("requires another click when the confirmed target changes", async () => {
    targetChanges = true;
    await render();
    await resume();
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([{ confirmation_token: "nonce-a" }]);
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain("重新确认");
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([{ confirmation_token: "nonce-a" }, { confirmation_token: "nonce-b" }]);
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
  });

  async function reparse() {
    const trigger = container.querySelector<HTMLButtonElement>('button[aria-label="其他处理方式"]');
    expect(trigger?.disabled).toBe(false);
    await act(async () => {
      trigger!.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowDown", bubbles: true }));
    });
    const item = document.querySelector<HTMLElement>('[role="menuitem"][aria-label="从头处理整份文档"]');
    expect(item?.textContent).toContain("可能产生费用");
    expect(posts).toEqual([]);
    await act(async () => item!.click());
  }

  async function reprocess() {
    const buttons = container.querySelectorAll<HTMLButtonElement>('button[aria-label="重新处理"]');
    expect(buttons).toHaveLength(1);
    await act(async () => buttons[0].click());
  }

  it.each(["normal", "compact"] as const)("uses Reprocess for image-only recovery in the %s list", async (variant) => {
    current = imageFailure;
    await render(variant);
    expect(container.querySelector('button[title="重试图片向量化"]')).toBeNull();
    await reparse();
    const message = document.querySelector('[role="alertdialog"]')?.textContent;
    expect(message).toContain(current.filename);
    expect(message).toContain("额外费用");
    expect(message).toContain("已发布版本仍可检索");
    expect(message).toContain("选择“重新处理”");
    await clickDialogButton("取消");
    expect(replacementBodies).toEqual([{ restart_from_original: true }]);
    expect(container.textContent).toContain("缺少图片");
    await reprocess();
    expect(replacementBodies).toEqual([{ restart_from_original: true }, { retry_images_only: true }]);
  });

  it.each(["parsing", "chunking", "indexing", "extracting", "finalizing"])(
    "keeps the checkpoint retry after canceling a full restart during %s", async (stage) => {
      current = { ...paused, status: "failed", processing_stage: stage, has_publication: false };
      await render();
      await reparse();
      const dialog = document.querySelector('[role="alertdialog"]');
      expect(dialog?.textContent).toContain("从头处理整份文档？");
      expect(dialog?.textContent).not.toContain("已发布版本");
      await clickDialogButton("取消");
      await reprocess();
      expect(replacementBodies).toEqual([{ restart_from_original: true }, { retry_from_checkpoint: true }]);
    },
  );

  it("only starts a new attempt for a text failure after the user confirms", async () => {
    current = { ...paused, status: "failed", processing_stage: "extracting" };
    await render("compact");
    await reparse();
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([
      { restart_from_original: true }, { restart_from_original: true, confirmation_token: "nonce-a" },
    ]);
  });

  it("uses the separate confirmation token when the checkpoint cannot resume", async () => {
    current = { ...paused, status: "failed", processing_stage: "finalizing" };
    cannotResume = true;
    await render();
    await reprocess();
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain("无法从断点继续");
    expect(replacementBodies).toEqual([{ retry_from_checkpoint: true }]);
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([{ retry_from_checkpoint: true }, { confirmation_token: "nonce-a" }]);
  });

  it("keeps the existing action for a ready document", async () => {
    current = { ...paused, status: "ready", processing_stage: "ready" };
    await render();
    expect(container.querySelector('button[aria-label="其他处理方式"]')).toBeNull();
    await reprocess();
    expect(replacementBodies).toEqual([undefined]);
  });

  it("never falls back to full processing if another client finished the failed job", async () => {
    current = imageFailure;
    await render();
    current = { ...imageFailure, status: "ready", processing_stage: "ready", progress: 100, error: null };
    await reprocess();
    expect(replacementBodies).toEqual([{ retry_images_only: true }]);
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(container.textContent).toContain("就绪");
  });

  it("binds each confirmation to the explicit original-file request even after a target change", async () => {
    current = imageFailure;
    targetChanges = true;
    await render();
    await reparse();
    await clickDialogButton("从头处理");
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain("请重新确认");
    await clickDialogButton("从头处理");
    expect(replacementBodies).toEqual([
      { restart_from_original: true },
      { restart_from_original: true, confirmation_token: "nonce-a" },
      { restart_from_original: true, confirmation_token: "nonce-b" },
    ]);
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(container.textContent).toContain("等待处理");
  });

  it("still allows image retry for a document with no original", async () => {
    current = { ...imageFailure, original_file_available: false };
    await render();
    expect(container.querySelector('button[aria-label="其他处理方式"]')).toBeNull();
    await reprocess();
    expect(replacementBodies).toEqual([{ retry_images_only: true }]);
  });

  it("discards a stale confirmation once the failed image task is no longer current", async () => {
    current = imageFailure;
    await render();
    await reparse();
    expect(document.querySelector('[role="alertdialog"]')).not.toBeNull();
    current = { ...imageFailure, status: "extracting" };
    await act(async () => window.dispatchEvent(new Event("focus")));
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    current = imageFailure;
    await act(async () => window.dispatchEvent(new Event("focus")));
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(replacementBodies).toEqual([{ restart_from_original: true }]);
  });

  it("closes the confirmation and reports an unreadable original without requeueing", async () => {
    current = imageFailure;
    const error = vi.spyOn(toast, "error");
    await render();
    await reparse();
    missingOriginal = true;
    await clickDialogButton("从头处理");
    expect(document.querySelector('[role="alertdialog"]')).toBeNull();
    expect(error).toHaveBeenCalledWith(zh.DocumentList.originalUnavailable);
    expect(replacementBodies).toHaveLength(2);
    expect(container.textContent).toContain("缺少图片");
  });
});
