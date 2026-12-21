/** @vitest-environment jsdom */

import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { TooltipProvider } from "@/components/ui/tooltip";
import { api, ApiError } from "@/lib/api";
import type { SnapshotDetail, SnapshotOperation, Source, SourceSnapshot, SourceSnapshots } from "@/lib/types";
import zh from "@/messages/zh-CN.json";
import { SourceSnapshotsButton } from "./source-snapshots";

const source: Source = {
  id: "source", name: "Manual", description: "", source_type: "document", connector_kind: "file_upload",
  status: "active", document_count: 2, chunk_count: 6, event_count: 8,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-02-01T00:00:00Z",
  snapshot_count: 2, active_snapshot_id: "latest", snapshot_revision: 7, snapshot_operation_id: null,
};
const snapshot: SourceSnapshot = {
  id: "previous", name: "First edition", note: "Reviewed", created_at: source.created_at, updated_at: source.created_at,
  document_count: 1, chunk_count: 5, event_count: 7, size_bytes: 512, excluded_count: 0,
  extraction_models: ["extract"], embedding_model: "embed", embedding_dimensions: 1024,
  includes_vectors: false, requires_rebuild: true,
};
const history: SourceSnapshots = {
  source_id: source.id, revision: 7, active_snapshot_id: "latest", ready_count: 2, excluded_count: 0,
  busy_count: 0, total_bytes: 1024, operation: null,
  snapshots: [
    { ...snapshot, id: "latest", name: "Current", includes_vectors: true, requires_rebuild: false },
    snapshot,
  ],
};
const detail: SnapshotDetail = {
  snapshot, revision: 7,
  documents: [
    { id: "one", filename: "one.pdf", size_bytes: 256, chunk_count: 5, event_count: 7, change: "changed" },
    { id: "two", filename: "two.pdf", size_bytes: 256, chunk_count: 1, event_count: 1, change: "removed" },
  ],
};
const operation: SnapshotOperation = {
  id: "job", kind: "restore", snapshot_id: snapshot.id, status: "queued", progress: 0, elapsed_ms: null, error: null,
};
const restored: SourceSnapshots = {
  ...history, active_snapshot_id: snapshot.id, revision: 8, ready_count: 1,
  operation: { ...operation, status: "succeeded", elapsed_ms: 187, progress: 1 },
};

describe("source snapshot history", () => {
  let container: HTMLDivElement;
  let root: Root;
  const refreshed = vi.fn(async () => true);
  const onRestored = vi.fn();

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
    vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    refreshed.mockClear();
    onRestored.mockClear();
  });

  afterEach(async () => {
    await act(async () => root.unmount());
    container.remove();
    vi.useRealTimers();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function render(value: Source = source) {
    await act(async () => {
      root.render(
        <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={zh}>
          <TooltipProvider>
            <SourceSnapshotsButton
              key={value.id} source={value} timezone="Asia/Shanghai" refresh={() => refreshed()}
              onRestored={() => onRestored()}
            />
          </TooltipProvider>
        </NextIntlClientProvider>,
      );
    });
  }

  function button(label: string, index = 0) {
    const match = Array.from(document.querySelectorAll("button")).filter(
      (item) => item.getAttribute("aria-label") === label || item.textContent?.trim() === label,
    )[index];
    if (!match) throw new Error("Missing button " + label);
    return match;
  }

  const click = (label: string, index = 0) => act(async () => button(label, index).click());
  const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });

  it("loads history on demand and reads only the expanded version across unrelated renders", async () => {
    const list = vi.spyOn(api, "listSourceSnapshots").mockResolvedValue(history);
    const get = vi.spyOn(api, "getSourceSnapshot").mockResolvedValue(detail);
    await render();
    expect(button("管理快照").textContent).toContain("2");
    expect(list).not.toHaveBeenCalled();
    await click("管理快照");
    expect(button("切换到此快照").disabled).toBe(true);
    expect(document.querySelector("input")).toBeNull();
    expect(get).not.toHaveBeenCalled();
    await click("查看文档与差异", 1);
    await render({ ...source });
    expect(get).toHaveBeenCalledExactlyOnceWith("source", "previous");
    expect(document.body.textContent).toContain("移除two.pdf");
    expect(document.body.textContent).toContain("修改one.pdf");
    await advance(5000);
    expect(list).toHaveBeenCalledTimes(1);
    expect(refreshed).not.toHaveBeenCalled();
  });

  it("keeps the accepted receipt after close and retries both list and source refresh failures", async () => {
    const list = vi.spyOn(api, "listSourceSnapshots")
      .mockResolvedValueOnce(history)
      .mockRejectedValueOnce(new Error("temporary"))
      .mockResolvedValueOnce({ ...history, operation })
      .mockResolvedValue(restored);
    vi.spyOn(api, "getSourceSnapshot").mockResolvedValue(detail);
    let accept!: (op: SnapshotOperation) => void;
    const restore = vi.spyOn(api, "restoreSourceSnapshot")
      .mockReturnValue(new Promise((resolve) => { accept = resolve; }));
    refreshed.mockResolvedValueOnce(false);
    await render();
    await click("管理快照");
    await click("切换到此快照", 1);
    expect(document.body.textContent).toContain(zh.Snapshots.rebuildMissing);
    expect(restore).not.toHaveBeenCalled();
    await click("确认切换");
    await click("关闭");
    await act(async () => accept(operation));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(restore).toHaveBeenCalledExactlyOnceWith("source", "previous", 7);
    expect(list).toHaveBeenCalledTimes(2);
    await advance(300);
    expect(list).toHaveBeenCalledTimes(3);
    await advance(150);
    await render({ ...source });
    await advance(100);
    expect(refreshed).toHaveBeenCalledTimes(1);
    expect(onRestored).toHaveBeenCalledTimes(1);
    await advance(2000);
    await advance(5000);
    expect(refreshed).toHaveBeenCalledTimes(2);
    expect(onRestored).toHaveBeenCalledTimes(1);
    expect(list).toHaveBeenCalledTimes(5);
  });

  it("backs off repeated status failures without losing a pending operation", async () => {
    const list = vi.spyOn(api, "listSourceSnapshots")
      .mockRejectedValueOnce(new Error("offline"))
      .mockRejectedValueOnce(new Error("offline"))
      .mockResolvedValue(restored);
    await render({ ...source, snapshot_operation_id: operation.id });
    await advance(300);
    await advance(599);
    expect(list).toHaveBeenCalledTimes(2);
    await advance(1);
    expect(list).toHaveBeenCalledTimes(3);
    expect(onRestored).toHaveBeenCalledOnce();
    expect(refreshed).toHaveBeenCalledOnce();
  });

  it("clears a stale confirmation error after the user reloads the comparison", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history)
      .mockResolvedValue({ ...history, revision: 8 });
    vi.spyOn(api, "getSourceSnapshot").mockResolvedValueOnce(detail).mockResolvedValue({ ...detail, revision: 8 });
    vi.spyOn(api, "restoreSourceSnapshot").mockRejectedValueOnce(new ApiError(409, "conflict", "changed in another tab"));
    await render();
    await click("管理快照");
    await click("切换到此快照", 1);
    await click("确认切换");
    expect(document.body.textContent).toContain("changed in another tab");
    expect(button("确认切换").disabled).toBe(true);
    await click("刷新差异");
    expect(document.body.textContent).not.toContain("changed in another tab");
    expect(button("确认切换").disabled).toBe(false);
  });

  it("resumes from the source operation id even if the first read is already terminal", async () => {
    const list = vi.spyOn(api, "listSourceSnapshots").mockResolvedValue(restored);
    await render({ ...source, snapshot_operation_id: operation.id });
    expect(onRestored).toHaveBeenCalledOnce();
    expect(refreshed).toHaveBeenCalledOnce();
    await render({ ...source, snapshot_revision: 8, active_snapshot_id: "previous" });
    await advance(3000);
    expect(list).toHaveBeenCalledTimes(1);
  });

  it("requires a fresh comparison before restoring, and blocks writes during processing", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history)
      .mockResolvedValueOnce({ ...history, revision: 8, busy_count: 1 })
      .mockResolvedValue({ ...history, revision: 8, ready_count: 1, excluded_count: 1 });
    vi.spyOn(api, "getSourceSnapshot").mockResolvedValue({ ...detail, revision: 8 });
    const restore = vi.spyOn(api, "restoreSourceSnapshot");
    await render();
    await click("管理快照");
    await click("切换到此快照", 1);
    expect(document.body.textContent).toContain(zh.Snapshots.stale);
    expect(button("确认切换").disabled).toBe(true);
    await click("刷新差异");
    expect(document.body.textContent).not.toContain(zh.Snapshots.stale);
    expect(button("确认切换").disabled).toBe(true);
    expect(button("创建快照").disabled).toBe(true);
    await advance(4000);
    expect(button("确认切换").disabled).toBe(false);
    expect(button("创建快照").disabled).toBe(false);
    expect(restore).not.toHaveBeenCalled();
  });

  it("explains an incomplete image index and blocks only creation, including an open form", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history)
      .mockResolvedValue({ ...history, revision: 8, ready_count: 1, excluded_count: 1, incomplete_image_documents: "two.pdf" });
    await render();
    await click("管理快照");
    await click("创建快照");
    await render({ ...source, snapshot_revision: 8 });
    expect(document.body.textContent).toContain("two.pdf 的图片索引尚未完成");
    expect(button("创建快照").disabled).toBe(true);
    expect(button("保存快照").disabled).toBe(true);
    expect(button("切换到此快照", 1).disabled).toBe(false);
  });

  it("creates from an empty history using the reviewed revision and vector setting", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce({
      ...history, snapshots: [], active_snapshot_id: null, total_bytes: 0,
    }).mockResolvedValue({ ...history, operation: { ...operation, kind: "create", status: "succeeded", elapsed_ms: 15 } });
    const create = vi.spyOn(api, "createSourceSnapshot").mockResolvedValue({ ...operation, kind: "create" });
    await render({ ...source, snapshot_count: 0, active_snapshot_id: null });
    await click("管理快照");
    expect(document.body.textContent).toContain(zh.Snapshots.empty);
    await click("创建快照");
    await act(async () => document.querySelector<HTMLButtonElement>('[role="switch"]')!.click());
    await click("保存快照");
    expect(create).toHaveBeenCalledExactlyOnceWith(source.id, {
      name: "", note: "", include_vectors: false, expected_revision: 7,
    });
    expect(document.body.textContent).toContain("上次保存用时 15 毫秒");
    expect(refreshed).toHaveBeenCalledOnce();
  });

  it("edits metadata without creating a new snapshot or refreshing the live documents", async () => {
    const edited = { ...snapshot, name: "Revised", note: "Published" };
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history)
      .mockResolvedValue({ ...history, snapshots: [history.snapshots[0], edited] });
    const update = vi.spyOn(api, "updateSourceSnapshot").mockResolvedValue(edited);
    await render();
    await click("管理快照");
    await click("编辑名称和备注", 1);
    await act(async () => {
      for (const [selector, value] of [["input", " Revised "], ["textarea", "Published"]]) {
        const field = document.querySelector(selector)!;
        Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), "value")!.set!.call(field, value);
        field.dispatchEvent(new Event("input", { bubbles: true }));
      }
    });
    await click("保存修改");
    expect(update).toHaveBeenCalledExactlyOnceWith("source", "previous", { name: edited.name, note: edited.note });
    expect(document.querySelector('article[aria-label="Revised"]')?.textContent).toContain(edited.note);
    expect(refreshed).not.toHaveBeenCalled();
  });

  it("keeps the source in sync when cleanup reports an error after deleting the active snapshot", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history)
      .mockRejectedValueOnce(new Error("offline")).mockResolvedValue({
      ...history, snapshots: [snapshot], active_snapshot_id: null, revision: 8,
    });
    const remove = vi.spyOn(api, "deleteSourceSnapshot").mockRejectedValue(new ApiError(503, "cleanup", "retry"));
    await render();
    await click("管理快照");
    await click("删除快照");
    expect(document.body.textContent).toContain(zh.Snapshots.unlink);
    expect(remove).not.toHaveBeenCalled();
    await click("确认删除");
    expect(remove).toHaveBeenCalledExactlyOnceWith("source", "latest");
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("retry");
    await advance(2000);
    expect(document.querySelector('article[aria-label="Current"]')).toBeNull();
    expect(refreshed).toHaveBeenCalledOnce();
    expect(remove).toHaveBeenCalledOnce();
  });

  it("discovers a completed switch in another tab on reopening without replaying it", async () => {
    vi.spyOn(api, "listSourceSnapshots").mockResolvedValueOnce(history).mockResolvedValue(restored);
    const restore = vi.spyOn(api, "restoreSourceSnapshot");
    await render();
    await click("管理快照");
    await click("关闭");
    await click("管理快照");
    expect(onRestored).toHaveBeenCalledOnce();
    expect(refreshed).toHaveBeenCalledOnce();
    expect(restore).not.toHaveBeenCalled();
    expect(document.body.textContent).toContain("上次切换用时 187 毫秒");
  });
});
