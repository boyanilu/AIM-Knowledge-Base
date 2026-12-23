/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { KnowledgeBundleExportDialog } from "@/components/features/knowledge-bundle-export-dialog";
import { useKnowledgeBundleTransferPolling } from "@/components/features/knowledge-bundle-transfer";
import { api } from "@/lib/api";
import type { KnowledgeBundleTransfer, Source } from "@/lib/types";
import zh from "@/messages/zh-CN.json";

vi.mock("./knowledge-bundle-transfer", () => ({
  useKnowledgeBundleTransferPolling: vi.fn(),
}));

function transferFixture(): KnowledgeBundleTransfer {
  return {
    id: "export-1",
    direction: "export",
    status: "EXPORTING",
    progress: 0.2,
    sources: [],
    skipped_sources: [
      { source_id: "empty", name: "Empty source", reason: "no_ready_documents" },
    ],
    imported_sources: [],
    include_originals: true,
    include_vectors: true,
    conflicts: [],
    allowed_actions: [],
    decision_token: null,
    artifact_name: null,
    record_counts: {},
    progress_detail: {},
    validation_report: null,
    warnings: [
      { source_id: "src-a", code: "vectors_unavailable" },
      { document_id: "doc-1", code: "original_missing" },
      { document_id: "doc-2", code: "original_missing" },
      { source_id: "src-a", code: "image_vectors_missing", count: 3 },
    ],
    error: null,
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
  };
}

const sources: Source[] = [
  {
    id: "src-a",
    name: "Alpha",
    description: "",
    source_type: "document",
    connector_kind: "file_upload",
    status: "active",
    document_count: 1,
    chunk_count: 0,
    event_count: 0,
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
  },
];

describe("KnowledgeBundleExportDialog", () => {
  let container: HTMLDivElement | null = null;
  let root: Root | null = null;

  beforeEach(() => {
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("matchMedia", () => ({
      matches: false,
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      addListener: vi.fn(),
      removeListener: vi.fn(),
    }));
    vi.stubGlobal("ResizeObserver", class {
      observe() {}
      unobserve() {}
      disconnect() {}
    });
  });

  afterEach(async () => {
    const current = root;
    if (current) await act(async () => current.unmount());
    container?.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  function button(label: string) {
    const found = Array.from(document.querySelectorAll("button")).find(
      (item) => item.textContent?.trim() === label,
    );
    if (!found) throw new Error(`Missing button ${label}`);
    return found;
  }

  function task(label: string) {
    const rows = document.querySelectorAll('section[aria-labelledby="knowledge-bundle-export-tasks"] li');
    return Array.from(rows).find((row) => row.textContent?.startsWith(label));
  }

  async function start({ vectors = true } = {}) {
    const onOpenChange = vi.fn();
    container = document.createElement("div");
    document.body.append(container);
    const mounted = createRoot(container);
    root = mounted;
    await act(async () => {
      mounted.render(
        <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={zh}>
          <KnowledgeBundleExportDialog
            open
            onOpenChange={onOpenChange}
            sources={sources}
            allSources={false}
          />
        </NextIntlClientProvider>,
      );
    });

    if (!vectors) {
      await act(async () => document.getElementById("knowledge-bundle-include-vectors")!.click());
    }
    await act(async () => button("开始导出").click());
    return onOpenChange;
  }

  it("keeps source, graph, vector and original progress on their own steps as polling advances", async () => {
    const transfer = transferFixture();
    transfer.progress_detail = { phase: "snapshot", completed_sources: 0, total_sources: 2 };
    vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue(transfer);
    await start();
    const { onTransfer } = vi.mocked(useKnowledgeBundleTransferPolling).mock.lastCall![0];
    const update = (progress_detail: KnowledgeBundleTransfer["progress_detail"]) =>
      act(async () => onTransfer({ ...transfer, progress_detail }));
    const { taskInitLabel, taskSnapshotLabel, taskVectorsLabel, taskOriginalsLabel } = zh.KnowledgeBundle;
    expect(task(taskInitLabel)?.textContent).toContain("信源 0/2");

    for (const [kind, unit] of Object.entries({
      documents: "文档", chunks: "文本分块", entities: "实体", events: "事件", event_entities: "事件与实体关联",
    })) {
      await update({ phase: "snapshot", kind, completed: 10, total: 20 });
      expect(task(taskSnapshotLabel)?.textContent).toContain(`${unit} 10/20`);
    }
    expect(task(taskVectorsLabel)?.textContent).toContain("等待中");

    await update({
      phase: "vectors", kind: "entity.name", completed: 9192, total: 9240, source_index: 2, total_sources: 2,
    });
    expect(document.body.textContent).toContain("信源 2/2");
    expect(task(taskSnapshotLabel)?.textContent).toContain(zh.KnowledgeBundle.taskSnapshotDone);
    expect(task(taskVectorsLabel)?.textContent).toContain("实体名称向量 9,192/9,240");
    expect(task(taskVectorsLabel)?.querySelector('[role="status"]')).toBeTruthy();
    expect(document.body.textContent).not.toContain("信源 9,192/9,240");

    await update({ phase: "snapshot_complete", kind: "complete", completed: 28720, total: 28720 });
    expect(task(taskVectorsLabel)?.textContent).toContain(zh.KnowledgeBundle.taskWaitingImages);
    expect(document.body.textContent).not.toContain("28,720");
    await update({ phase: "originals" });
    expect(task(taskOriginalsLabel)?.querySelector('[role="status"]')).toBeTruthy();
    await update({ phase: "image_vectors" });
    expect(task(taskOriginalsLabel)?.textContent).toContain(zh.KnowledgeBundle.taskOriginalsDone);
    expect(task(taskVectorsLabel)?.textContent).toContain(zh.KnowledgeBundle.taskImageVectors);
    await update({ phase: "packaging" });
    expect(task(taskVectorsLabel)?.textContent).toContain(zh.KnowledgeBundle.taskVectorsDone);
  });

  it("tracks vector roles without originals and attributes a failure to the active step", async () => {
    const transfer = { ...transferFixture(), include_originals: false, warnings: [] };
    vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue(transfer);
    await start();
    const { onTransfer } = vi.mocked(useKnowledgeBundleTransferPolling).mock.lastCall![0];
    const { taskInitLabel, taskVectorsLabel, taskOriginalsLabel, status } = zh.KnowledgeBundle;
    expect(task(taskOriginalsLabel)).toBeUndefined();
    for (const [kind, unit] of Object.entries({
      "chunk.heading": "分块标题向量", "chunk.content": "分块正文向量",
      "event.title": "事件标题向量", "event.content": "事件正文向量",
      "event_entity.relation": "事件与实体关联向量",
    })) {
      await act(async () => onTransfer({
        ...transfer, progress_detail: { phase: "vectors", kind, completed: 0, total: 2474 },
      }));
      expect(task(taskVectorsLabel)?.textContent).toContain(`${unit} 0/2,474`);
    }
    await act(async () => onTransfer({ ...transfer, status: "FAILED", progress_detail: { phase: "vectors" } }));
    expect(task(taskVectorsLabel)?.textContent).toContain(status.FAILED);
    expect(task(taskInitLabel)?.textContent).not.toContain(status.FAILED);
  });

  it("omits unselected vectors and never labels unknown record counts as sources", async () => {
    const create = vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue({
      ...transferFixture(), include_vectors: false, warnings: [],
      progress_detail: { phase: "snapshot", kind: "unknown", completed: 10, total: 20 },
    });
    await start({ vectors: false });
    expect(create).toHaveBeenCalledWith(expect.objectContaining({ include_vectors: false }));
    expect(task(zh.KnowledgeBundle.taskVectorsLabel)).toBeUndefined();
    expect(task(zh.KnowledgeBundle.taskSnapshotLabel)?.textContent).toContain("处理中");
    expect(document.body.textContent).not.toContain("信源 10/20");
  });

  it("surfaces skipped sources and export warnings", async () => {
    vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue(transferFixture());
    await start();

    const text = document.body.textContent ?? "";
    expect(text).toContain("导出提示");
    expect(text).toContain("Empty source");
    expect(text).toContain("有 1 个信源因没有就绪文档而被跳过");
    expect(text).toContain("有 2 个原始文件缺失");
    expect(text).toContain("有 1 个信源没有可复用的向量");
    expect(text).toContain("有 3 张图片缺少可复用的向量");
  });

  it("keeps the dialog available for retry if cancellation fails", async () => {
    const transfer = transferFixture();
    vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue(transfer);
    const cancel = vi.spyOn(api, "cancelKnowledgeBundleExport")
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue({ ...transfer, status: "CANCELLED" });
    const onOpenChange = await start();
    await act(async () => button("取消导出").click());
    expect(cancel).toHaveBeenCalledWith(transfer.id);
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.cancelFailed);
    await act(async () => button("取消导出").click());
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("waits for the transfer ID when the X is clicked during submission", async () => {
    const transfer = transferFixture();
    let accept!: (value: KnowledgeBundleTransfer) => void;
    vi.spyOn(api, "exportKnowledgeBundle").mockReturnValue(new Promise((resolve) => { accept = resolve; }));
    const cancel = vi.spyOn(api, "cancelKnowledgeBundleExport")
      .mockResolvedValue({ ...transfer, status: "CANCELLED" });
    const onOpenChange = await start();
    await act(async () => button(zh.Common.close).click());
    expect(onOpenChange).not.toHaveBeenCalled();
    expect(button("正在取消…").disabled).toBe(true);
    await act(async () => accept(transfer));
    expect(cancel).toHaveBeenCalledExactlyOnceWith(transfer.id);
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });

  it("aborts a download without deleting the finished bundle", async () => {
    vi.spyOn(api, "exportKnowledgeBundle").mockResolvedValue({ ...transferFixture(), status: "READY" });
    const cancel = vi.spyOn(api, "cancelKnowledgeBundleExport");
    let finish!: (blob: Blob) => void;
    const download = vi.spyOn(api, "downloadKnowledgeBundleArtifact")
      .mockReturnValue(new Promise((resolve) => { finish = resolve; }));
    const click = vi.spyOn(HTMLAnchorElement.prototype, "click");
    const onOpenChange = await start();
    await act(async () => button("关闭").click());
    expect(download.mock.calls[0][1]?.aborted).toBe(true);
    await act(async () => finish(new Blob()));
    expect(click).not.toHaveBeenCalled();
    expect(cancel).not.toHaveBeenCalled();
    expect(onOpenChange).toHaveBeenCalledWith(false);
  });
});
