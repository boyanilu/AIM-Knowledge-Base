/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi, type Mock } from "vitest";

import {
  KnowledgeBundleImportDialog,
  KnowledgeBundleImportSummary,
} from "@/components/features/knowledge-bundle-import-dialog";
import { KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS } from "@/components/features/knowledge-bundle-transfer";
import { api, ApiError } from "@/lib/api";
import { knowledgeBundleArtifactFilename } from "@/lib/knowledge-bundle";
import type { KnowledgeBundleTransfer } from "@/lib/types";
import en from "@/messages/en-US.json";
import zh from "@/messages/zh-CN.json";

function transferFixture(overrides: Partial<KnowledgeBundleTransfer> = {}): KnowledgeBundleTransfer {
  return {
    id: "import-1",
    direction: "import",
    status: "DECISION_REQUIRED",
    progress: 0,
    source_ids: ["src-a", "src-b"],
    sources: [],
    imported_sources: [],
    include_originals: true,
    include_vectors: false,
    conflicts: [],
    allowed_actions: [],
    decision_token: null,
    artifact_name: null,
    record_counts: {},
    progress_detail: {},
    validation_report: null,
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
    ...overrides,
  };
}

function renderSummary(transfer: KnowledgeBundleTransfer) {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={zh}>
      <KnowledgeBundleImportSummary transfer={transfer} />
    </NextIntlClientProvider>,
  );
}

describe("KnowledgeBundleImportSummary", () => {
  it("shows per-source originals, transfer-level vectors, and per-source models", () => {
    const html = renderSummary(
      transferFixture({
        sources: [
          {
            source_id: "src-a",
            name: "Alpha",
            document_count: 3,
            originals_included: false,
            embedding_model: { model: "embed-a", dimensions: 128 },
          },
          {
            source_id: "src-b",
            name: "Beta",
            extraction_models: [{ model: "extract-b1" }, { model: "extract-b2" }],
          },
        ],
      }),
    );

    expect(html).toContain("2 个信源");
    // A 显式声明不含原件，不被包级 include_originals: true 覆盖。
    expect(html).toContain("不含原件");
    // B 没有源级字段，继承包级 include_originals: true。
    expect(html.match(/包含原件/g)).toHaveLength(2);
    // 包级 include_vectors: false。
    expect(html).toContain("不含向量");
    // 维度取自模型对象。
    expect(html).toContain("128 维");
    expect(html).toContain("向量模型：embed-a");
    // B 保持独立模型：缺向量模型显示「未提供」，不缺抽取模型两个都显示。
    expect(html).toContain("向量模型：未提供");
    expect(html).toContain("抽取模型：extract-b1、extract-b2");
  });

  it("renders source_id as the title when the current-stage source has no name", () => {
    const html = renderSummary(
      transferFixture({
        sources: [{ source_id: "src-x", slug: "pending" }],
      }),
    );

    expect(html).toContain("src-x");
  });

  it("distinguishes model compatibility from deployment-disabled vector reuse", () => {
    const html = renderSummary(
      transferFixture({
        sources: [
          {
            source_id: "src-disabled",
            name: "Disabled",
            vector_status: "disabled",
            vector_identity_status: "compatible",
            vector_reuse_roles: [],
            vector_rebuild_roles: ["chunk.content"],
          },
        ],
      }),
    );

    expect(html).toContain("模型匹配，但当前部署已禁用向量复用，本次全部重建");
    expect(html).not.toContain("向量可复用");
  });

  it("shows actual vector counts on completion even after a reset", () => {
    const html = renderSummary(transferFixture({
      status: "READY", reset_vectors: true,
      sources: [{ name: "Alpha", vector_counts: { total: 8, reused: 0, rebuilt: 8 } }],
    }));
    expect(html).toContain("已恢复 8 条文本和图谱向量，复用 0 条，补建 8 条");
    expect(html).not.toContain("可能产生费用");
  });

  it("falls back to role counts for older previews", () => {
    const html = renderSummary(
      transferFixture({
        sources: [
          {
            source_id: "src-partial",
            name: "Partial",
            vector_status: "partial",
            vector_identity_status: "partial",
            vector_reuse_roles: ["chunk.heading", "chunk.content"],
            vector_rebuild_roles: ["event.title"],
          },
        ],
      }),
    );

    expect(html).toContain("2/3 类向量可复用，其余将重建");
  });

  it("renders an empty sources list without fabricating sources", () => {
    const html = renderSummary(transferFixture({ sources: [], source_ids: [] }));

    expect(html).toContain("0 个信源");
    expect(html).not.toMatch(/<li(?:\s|>)/);
  });

  it("reports final image counts separately from sources without image search", () => {
    const html = renderSummary(transferFixture({
      status: "READY",
      sources: [
        { source_id: "a", image_index: { status: "enabled", total: 7, reused: 5, rebuilt: 2 } },
        { source_id: "b", image_index: { status: "no_originals", total: 0, reused: 0, rebuilt: 0 } },
        { source_id: "c", image_index: { status: "disabled", total: 3, reused: 0, rebuilt: 0 } },
      ],
    }));
    expect(html).toContain("已恢复 7 张图片的向量，复用 5 张，补建 2 张");
    expect(html).toContain(zh.KnowledgeBundle.imagesUnavailable);
    expect(html).toContain("保留 3 张图片，跳过图片索引");
    expect(html).not.toContain(zh.KnowledgeBundle.imageRebuildCost);
  });

  it("explains partial image reuse independently of text and graph compatibility", () => {
    const transfer = transferFixture({
      sources: [{
        source_id: "a",
        vector_status: "compatible",
        image_index: {
          status: "enabled", total: 536, reused: 532, rebuilt: 4,
          rebuild_reasons: { vector_missing: 1, input_changed: 2, unknown_future_reason: 1 },
        },
      }],
    });
    const html = renderSummary(transfer);
    expect(html).toContain("文本和图谱向量可复用");
    expect(html).toContain("预计复用 532 张，补建 4 张");
    expect(html).toContain("数据包未包含 1 张图片的向量");
    expect(html).toContain("2 张图片的内容或实际输入模型的标题、图注有变化");
    expect(html).not.toContain("unknown_future_reason");
    const withReset = renderSummary({ ...transfer, reset_vectors: true });
    expect(withReset).toContain("已选择重置向量，涉及 536 张图片");
    expect(withReset).not.toContain("数据包未包含");
  });
});

describe("knowledgeBundleArtifactFilename", () => {
  it("keeps the server artifact_name", () => {
    expect(
      knowledgeBundleArtifactFilename(transferFixture({ artifact_name: "export.zip" })),
    ).toBe("export.zip");
  });

  it("falls back to knowledge-bundle-{id}.zip when artifact_name is null", () => {
    expect(
      knowledgeBundleArtifactFilename(transferFixture({ artifact_name: null })),
    ).toBe("knowledge-bundle-import-1.zip");
  });

  it("sanitizes illegal filename characters", () => {
    expect(
      knowledgeBundleArtifactFilename(transferFixture({ artifact_name: "expo<rt>:?.zip" })),
    ).toBe("expo_rt___.zip");
  });
});

const conflictA = {
  bundle_source_id: "src-a",
  source_name: "Alpha",
  target_source_id: "local-a",
  target_source_name: "本地 A",
};
const conflictB = {
  bundle_source_id: "src-b",
  source_name: "Beta",
  target_source_id: "local-b",
  target_source_name: "本地 B",
};

function decisionTransfer(overrides: Partial<KnowledgeBundleTransfer> = {}): KnowledgeBundleTransfer {
  return transferFixture({
    status: "DECISION_REQUIRED",
    decision_token: "token-1",
    allowed_actions: ["new", "update"],
    sources: [
      { source_id: "src-a", name: "Alpha" },
      { source_id: "src-b", name: "Beta" },
      { source_id: "src-c", name: "Gamma" },
    ],
    conflicts: [conflictA, conflictB],
    ...overrides,
  });
}

function readyTransfer(): KnowledgeBundleTransfer {
  return transferFixture({ status: "READY", progress: 1, decision_token: "token-1" });
}

describe("KnowledgeBundleImportDialog overwrite scope", () => {
  let container: HTMLDivElement;
  let root: Root;
  let uploadMock: ReturnType<typeof vi.fn>;
  let decideMock: ReturnType<typeof vi.fn>;
  let getTransferMock: ReturnType<typeof vi.fn>;
  let onImported: Mock<() => void>;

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
    uploadMock = vi.spyOn(api, "uploadKnowledgeBundle");
    decideMock = vi.spyOn(api, "decideKnowledgeBundleImport");
    getTransferMock = vi.spyOn(api, "getKnowledgeBundleTransfer");
    onImported = vi.fn();
  });

  afterEach(async () => {
    if (root) await act(async () => root.unmount());
    container?.remove();
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  async function mountDialog(options: { transfer: KnowledgeBundleTransfer; english?: boolean }) {
    uploadMock.mockResolvedValue(options.transfer);
    container = document.createElement("div");
    document.body.append(container);
    root = createRoot(container);
    await showDialog(true, options.english);
  }

  async function showDialog(open: boolean, english = false) {
    await act(async () => {
      root.render(
        <NextIntlClientProvider
          locale={english ? "en-US" : "zh-CN"} timeZone="Asia/Shanghai" messages={english ? en : zh}
        >
          <KnowledgeBundleImportDialog
            open={open}
            onOpenChange={() => {}}
            onImported={onImported}
            onLegacyImport={async () => {}}
          />
        </NextIntlClientProvider>,
      );
    });
  }

  async function chooseFile(name = "bundle.zip") {
    // Radix Dialog 通过 portal 渲染到 document.body，而非 container。
    const input = document.querySelector<HTMLInputElement>("#knowledge-bundle-import-file");
    expect(input).not.toBeNull();
    const file = new File(["zip-bytes"], name, { type: "application/zip" });
    Object.defineProperty(input, "files", { configurable: true, value: [file] });
    await act(async () => {
      input!.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await act(async () => {});
  }

  function overwriteRadio() {
    return document.querySelector<HTMLInputElement>(
      'input[name="knowledge-bundle-import-action"][value="overwrite"]',
    );
  }

  function buttonByText(text: string) {
    return Array.from(document.querySelectorAll("button")).find(
      (button) => button.textContent?.trim() === text,
    );
  }

  it.each(["preview", "decision"] as const)("ignores an old %s after reopening with a new file", async (stage) => {
    let resolveOld!: (result: KnowledgeBundleTransfer) => void;
    const old = new Promise<KnowledgeBundleTransfer>((resolve) => { resolveOld = resolve; });
    await mountDialog({ transfer: decisionTransfer({ id: "A" }) });
    if (stage === "preview") uploadMock.mockReturnValueOnce(old);
    else decideMock.mockReturnValueOnce(old);
    await chooseFile("A.zip");
    if (stage === "decision") {
      await act(async () => buttonByText(zh.KnowledgeBundle.createNew)!.click());
    }
    await showDialog(false);
    await showDialog(true);
    uploadMock.mockResolvedValue(decisionTransfer({ id: "B" }));
    await chooseFile("B.zip");
    await act(async () => resolveOld(stage === "preview" ? decisionTransfer({ id: "A" }) : readyTransfer()));
    expect(document.body.textContent).toContain("B.zip");
    expect(onImported).not.toHaveBeenCalled();
    decideMock.mockResolvedValue(readyTransfer());
    await act(async () => buttonByText(zh.KnowledgeBundle.createNew)!.click());
    expect(decideMock).toHaveBeenLastCalledWith("B", { action: "create_new" });
    expect(onImported).toHaveBeenCalledTimes(1);
  });

  it("lists every conflict target and keeps conflict-free sources out of the overwrite scope", async () => {
    await mountDialog({ transfer: decisionTransfer() });
    await chooseFile();

    const list = document.querySelector('[aria-label="检测到 2 个信源冲突"]');
    expect(list).not.toBeNull();
    expect(list!.children).toHaveLength(2);
    expect(list!.textContent).toContain("Alpha → 本地 A");
    expect(list!.textContent).toContain("Beta → 本地 B");
    expect(list!.textContent).not.toContain("Gamma");
    expect(document.body.textContent).toContain("将覆盖以下 2 个已有信源；包内其余信源将新建。");
  });

  it("requires a distinct target or an explicit new source for every ambiguous match", async () => {
    decideMock.mockResolvedValue(readyTransfer());
    await mountDialog({
      transfer: decisionTransfer({
        conflicts: ["a", "b"].map((id) => ({
          bundle_source_id: id, source_name: "Guide", target_candidates: [{ id: "local", name: "Guide" }],
        })),
      }),
    });
    await chooseFile();
    const choices = document.querySelectorAll<HTMLSelectElement>('ul[aria-label="检测到 2 个信源冲突"] select');
    expect(choices).toHaveLength(2);
    expect(overwriteRadio()!.disabled).toBe(true);
    await act(async () => {
      choices[0].value = "target:local";
      choices[0].dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(choices[1].querySelector<HTMLOptionElement>('option[value="target:local"]')!.disabled).toBe(true);
    expect(overwriteRadio()!.disabled).toBe(true);
    await act(async () => {
      choices[1].value = "new";
      choices[1].dispatchEvent(new Event("change", { bubbles: true }));
    });
    expect(overwriteRadio()!.disabled).toBe(false);
    expect(overwriteRadio()!.checked).toBe(false);
    await act(async () => overwriteRadio()!.click());
    await act(async () => buttonByText("覆盖更新已有信源")!.click());
    expect(decideMock).toHaveBeenCalledWith("import-1", {
      action: "overwrite", target_source_ids: { a: "local", b: null },
    });
  });

  it("disables the overwrite option uniformly without the update permission", async () => {
    decideMock.mockResolvedValue(readyTransfer());
    await mountDialog({
      transfer: decisionTransfer({ allowed_actions: ["new"] }),
    });
    await chooseFile();

    expect(overwriteRadio()).not.toBeNull();
    expect(overwriteRadio()!.disabled).toBe(true);
    // 提交路径保持一致：只可能按 create_new 提交，永不提交 update。
    await act(async () => {
      buttonByText("创建为新信源")!.click();
    });
    await act(async () => {});
    expect(decideMock).toHaveBeenCalledTimes(1);
    expect(decideMock).toHaveBeenCalledWith("import-1", { action: "create_new" });
  });

  it("disables the overwrite option when any conflict is missing a target", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        allowed_actions: ["new", "update"],
        conflicts: [conflictA, { bundle_source_id: "src-b", source_name: "Beta" }],
      }),
    });
    await chooseFile();

    expect(overwriteRadio()!.disabled).toBe(true);
  });

  it("never grants the overwrite option from a matching source name alone", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        allowed_actions: ["new", "update"],
        conflicts: [{ bundle_source_id: "src-a", source_name: "Alpha" }],
      }),
    });
    await chooseFile();

    expect(overwriteRadio()!.disabled).toBe(true);
  });

  it("falls back to source ids when conflict names are missing", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        allowed_actions: ["new", "update"],
        conflicts: [{ bundle_source_id: "src-a", target_source_id: "local-a" }],
      }),
    });
    await chooseFile();

    const list = document.querySelector('[aria-label="检测到 1 个信源冲突"]');
    expect(list).not.toBeNull();
    expect(list!.textContent).toContain("src-a → local-a");
  });

  const saved = {
    action: "new" as const,
    reset_vectors: false,
    progress: 0.57,
    phase: "restoring_vectors",
    completed_segments: 3,
    total_segments: 9,
    completed_records: 6250,
    total_records: 17963,
  };

  it.each([true, false])("offers saved segments and honors resume=%s", async (resume) => {
    decideMock.mockResolvedValue(readyTransfer());
    await mountDialog({ transfer: decisionTransfer({ conflicts: [], progress_detail: { resume: saved } }) });
    await chooseFile();

    expect(overwriteRadio()).toBeNull();
    const checkbox = document.querySelector<HTMLButtonElement>("#knowledge-bundle-resume")!;
    expect(checkbox.getAttribute("aria-checked")).toBe("true");
    expect(document.body.textContent).toContain("上次进度 57%");
    expect(document.body.textContent).toContain("向量索引 · 已保存 3/9 段");
    expect(document.body.textContent).toContain("6,250 / 17,963 条记录");
    if (!resume) await act(async () => checkbox.click());
    await act(async () => buttonByText(resume ? "继续导入" : "创建为新信源")!.click());
    expect(decideMock).toHaveBeenCalledWith("import-1", {
      action: "create_new",
      ...(!resume ? { resume: false } : {}),
    });
  });

  it("requires an explicit overwrite choice before continuing an earlier update", async () => {
    const resume = { ...saved, action: "update" as const };
    await mountDialog({ transfer: decisionTransfer({ progress_detail: { resume } }) });
    await chooseFile();
    expect(overwriteRadio()!.checked).toBe(false);
    expect(buttonByText("继续覆盖更新")).toBeUndefined();
    await act(async () => overwriteRadio()!.click());
    expect(buttonByText("继续覆盖更新")).toBeDefined();
    expect(decideMock).not.toHaveBeenCalled();
  });

  it("only continues an ambiguous update after the same target is explicitly chosen again", async () => {
    const resume = { ...saved, action: "update" as const, target_source_ids: { a: "new" } };
    await mountDialog({
      transfer: decisionTransfer({
        progress_detail: { resume },
        conflicts: [{
          bundle_source_id: "a", source_name: "Guide",
          target_candidates: ["other", "new"].map((id) => ({ id, name: "Guide" })),
        }],
      }),
    });
    await chooseFile();
    const choice = document.querySelector<HTMLSelectElement>('ul[aria-label="检测到 1 个信源冲突"] select')!;
    expect(choice.value).toBe("");
    expect(choice.textContent).toContain("Guide (new)（上次选择）");
    for (const id of ["other", "new"]) {
      await act(async () => {
        choice.value = `target:${id}`;
        choice.dispatchEvent(new Event("change", { bubbles: true }));
      });
      expect(overwriteRadio()!.checked).toBe(false);
      await act(async () => overwriteRadio()!.click());
      expect(Boolean(buttonByText("继续覆盖更新"))).toBe(id === "new");
      expect(document.body.textContent?.includes("更改目标会从头导入")).toBe(id === "other");
    }
  });

  it("shows the last saved segment and re-upload guidance after a failed import", async () => {
    await mountDialog({
      transfer: transferFixture({
        status: "FAILED",
        progress: saved.progress,
        progress_detail: { ...saved, can_resume: true },
      }),
    });
    await chooseFile();
    const alert = document.querySelector('#knowledge-bundle-import-progress[role="alert"]');
    expect(alert?.textContent).toBe("处理失败");
    expect(alert?.querySelector('svg[aria-hidden="true"]')).not.toBeNull();
    expect(document.body.textContent).toContain("总进度 57%");
    expect(document.body.textContent).toContain("向量索引 · 已保存 3/9 段");
    expect(document.body.textContent).toContain("重新上传同一份 ZIP");
  });

  it("clears transient polling errors and reports the final validation failure at 2%", async () => {
    const validating = transferFixture({
      status: "VALIDATING", progress: 0.02, error: { code: "service_unavailable", retryable: true },
    });
    getTransferMock.mockRejectedValueOnce(new Error("poll interrupted")).mockResolvedValueOnce({
      ...validating, status: "FAILED",
      error: { stage: "octx_validate", code: "knowledge_bundle_integrity", message: "private response" },
    });
    vi.useFakeTimers();
    try {
      await mountDialog({ transfer: validating });
      await chooseFile();
      expect(document.body.textContent).not.toContain("处理失败");
      expect(document.body.textContent).not.toContain(zh.KnowledgeBundle.failure.unavailable);
      await act(async () => { await vi.advanceTimersByTimeAsync(KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS); });
      expect(document.body.textContent).toContain("poll interrupted");
      await act(async () => { await vi.advanceTimersByTimeAsync(KNOWLEDGE_BUNDLE_POLL_INTERVAL_MS * 2); });
      expect(document.body.textContent).not.toContain("poll interrupted");
      expect(document.body.textContent).toContain("总进度 2%");
      expect(document.body.textContent).toContain("数据包预检");
      expect(document.body.textContent).toContain(zh.KnowledgeBundle.failure.integrity);
      expect(document.body.textContent).not.toContain("private response");
    } finally {
      vi.useRealTimers();
    }
  });

  it("distinguishes incomplete images from a confirmed path limit and preserves progress at 80%", async () => {
    await mountDialog({ transfer: transferFixture({
      status: "FAILED", progress: 0.8,
      progress_detail: {
        phase: "restoring_images", completed_records: 0, total_records: 536,
        completed_segments: 0, total_segments: 1, can_resume: true,
      },
      error: {
        code: "knowledge_bundle_images_incomplete", job_id: "a".repeat(32),
        details: { missing_files: 3, invalid_paths: 1 }, message: "private path",
      },
    }) });
    await chooseFile();
    expect(document.body.textContent).toContain("图片向量 · 已保存 0/1 段");
    expect(document.body.textContent).toContain("总进度 80%");
    expect(document.body.textContent).toContain("缺失或无法读取的图片有 3 张，无效路径有 1 条");
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.failure.checkImages);
    expect(document.body.textContent).toContain(`任务编号 ${"a".repeat(32)}`);
    expect(document.body.textContent).not.toContain(zh.KnowledgeBundle.failure.path);
    expect(document.body.textContent).not.toContain("private path");
    expect(document.body.textContent).toContain("重新上传同一份 ZIP");
  });

  it("links a dimension mismatch to embedding settings without suggesting a stale resume", async () => {
    await mountDialog({ english: true, transfer: transferFixture({
      status: "FAILED", progress: 0.57, progress_detail: { ...saved, can_resume: true },
      error: { code: "vector_schema_dimension_mismatch", details: { index_dimensions: 1024, expected_dimensions: 2560 } },
    }) });
    await chooseFile();
    expect(document.body.textContent).toContain("The index has 1024 dimensions");
    expect(document.body.textContent).toContain("requires 2560");
    expect(document.body.textContent).not.toContain(en.KnowledgeBundle.retrySameZip);
    expect(document.querySelector('a[href="/settings?tab=model&section=embedding"]')?.textContent)
      .toBe(en.KnowledgeBundle.failure.openSettings);
  });

  it("redacts unrecognized historic errors and explains a stale checkpoint", async () => {
    await mountDialog({ transfer: transferFixture({
      status: "FAILED", progress: saved.progress, error: { code: "unsafe", message: "SELECT private" },
      progress_detail: { ...saved, restore_config_changed: true, can_resume: true },
    }) });
    await chooseFile();
    expect(document.body.textContent).not.toContain("SELECT private");
    expect(document.body.textContent).not.toContain("任务编号 import-1");
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.failure.unknown);
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.failure.changed);
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.failure.openSettings);
    expect(document.body.textContent).not.toContain("重新上传同一份 ZIP");
  });

  it("loads failed imports on demand and confirms cleanup of one saved attempt", async () => {
    const t = zh.KnowledgeBundle.discard;
    const item = { id: "failed-1", source_name: "Manual", created_at: "2026-05-01T10:00:00Z" };
    const list = vi.spyOn(api, "listFailedBundleImports").mockRejectedValueOnce(new Error("private"));
    const discard = vi.spyOn(api, "discardFailedBundleImport").mockResolvedValue(undefined);
    await mountDialog({ transfer: decisionTransfer() });
    await act(async () => buttonByText(t.manage)!.click());
    expect(document.body.textContent).toContain(t.error);
    expect(document.body.textContent).not.toContain("private");
    let resolveList!: (items: typeof item[]) => void;
    list.mockImplementationOnce(() => new Promise(resolve => { resolveList = resolve; }));
    await act(async () => buttonByText(t.manage)!.click());
    expect(buttonByText(t.manage)!.disabled).toBe(true);
    await act(async () => resolveList([item]));
    await act(async () => buttonByText(t.action)!.click());
    expect(discard).not.toHaveBeenCalled();
    expect(document.querySelector('[role="alertdialog"]')?.textContent).toContain("Manual");
    await act(async () => buttonByText(t.delete)!.click());
    expect(discard).toHaveBeenCalledWith(item.id);
    expect(document.body.textContent).toContain(t.empty);
  });

  it("submits a single overwrite decision for the whole bundle", async () => {
    decideMock.mockResolvedValue(readyTransfer());
    await mountDialog({ transfer: decisionTransfer() });
    await chooseFile();

    await act(async () => {
      overwriteRadio()!.click();
    });
    expect(overwriteRadio()!.checked).toBe(true);
    await act(async () => {
      buttonByText("覆盖更新已有信源")!.click();
    });
    await act(async () => {});

    expect(decideMock).toHaveBeenCalledTimes(1);
    expect(decideMock).toHaveBeenCalledWith("import-1", { action: "overwrite" });
    expect(onImported).toHaveBeenCalled();
  });

  it("returns to the file picker for a legacy import without a verified uploader", async () => {
    decideMock.mockRejectedValue(new ApiError(409, "knowledge_bundle_reupload_required", "Unknown uploader"));
    await mountDialog({ transfer: decisionTransfer() });
    await chooseFile();
    await act(async () => buttonByText("创建为新信源")!.click());
    expect(document.querySelector('[role="alert"]')?.textContent).toContain("请重新上传 ZIP 文件");
    expect(document.querySelector("#knowledge-bundle-import-dropzone")).not.toBeNull();
    expect(buttonByText("创建为新信源")).toBeUndefined();
    expect(uploadMock).toHaveBeenCalledTimes(1);
  });

  it("shows the backend conflict error without re-uploading or retrying the decision", async () => {
    decideMock.mockRejectedValue(
      new ApiError(409, "knowledge_bundle_targets_changed", "目标信源在导出后已变化，请重新确认。"),
    );
    await mountDialog({ transfer: decisionTransfer() });
    await chooseFile();

    await act(async () => {
      overwriteRadio()!.click();
    });
    await act(async () => {
      buttonByText("覆盖更新已有信源")!.click();
    });
    await act(async () => {});

    expect(document.querySelector('[role="alert"]')?.textContent).toContain(
      "目标信源在导出后已变化，请重新确认。",
    );
    expect(uploadMock).toHaveBeenCalledTimes(1);
    expect(decideMock).toHaveBeenCalledTimes(1);
    expect(getTransferMock).not.toHaveBeenCalled();
  });

  it("offers an explicit vector reset for missing or incompatible vectors", async () => {
    decideMock.mockResolvedValue(readyTransfer());
    await mountDialog({
      transfer: decisionTransfer({
        sources: [
          { source_id: "src-a", name: "Alpha", vector_status: "missing" },
          { source_id: "src-b", name: "Beta", vector_status: "incompatible" },
          { source_id: "src-c", name: "Gamma", vector_status: "compatible" },
        ],
      }),
    });
    await chooseFile();

    expect(document.body.textContent).toContain("向量数据为空");
    expect(document.body.textContent).toContain("向量与当前配置不匹配");
    expect(document.body.textContent).toContain("向量可复用");
    const reset = document.querySelector<HTMLButtonElement>(
      'button[role="checkbox"]#knowledge-bundle-reset-vectors',
    );
    expect(reset).not.toBeNull();
    await act(async () => {
      reset!.click();
    });
    expect(reset!.getAttribute("aria-checked")).toBe("true");
    await act(async () => {
      buttonByText("创建为新信源")!.click();
    });
    await act(async () => {});

    expect(decideMock).toHaveBeenCalledWith("import-1", {
      action: "create_new",
      reset_vectors: true,
    });
  });

  it("counts individual missing vectors across sources and updates the preview on reset", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        sources: [
          {
            source_id: "src-a",
            name: "Alpha",
            vector_status: "partial",
            vector_identity_status: "partial",
            vector_reuse_roles: ["chunk.content", "chunk.heading"],
            vector_rebuild_roles: ["chunk.heading"],
            vector_counts: { total: 912, reused: 911, rebuilt: 1 },
          },
          {
            source_id: "src-b",
            name: "Beta",
            vector_status: "missing",
            vector_counts: { total: 2, reused: 0, rebuilt: 2 },
          },
        ],
      }),
    });
    await chooseFile();

    expect(document.body.textContent).toContain("文本和图谱向量共 912 条，预计复用 911 条，补建 1 条");
    expect(document.body.textContent).toContain("共需补建 3 条文本和图谱向量");
    expect(document.body.textContent).not.toContain("类向量可复用");
    const reset = document.querySelector<HTMLButtonElement>("#knowledge-bundle-reset-vectors");
    await act(async () => reset!.click());
    expect(document.body.textContent).toContain("预计复用 0 条，补建 912 条");
    expect(document.body.textContent).toContain("共需补建 914 条文本和图谱向量");
    await act(async () => reset!.click());
    expect(document.body.textContent).toContain("共需补建 3 条文本和图谱向量");
  });

  it("updates image reuse and cost before confirming a forced reset", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        sources: [{
          source_id: "src-a", vector_status: "compatible",
          image_index: { status: "enabled", total: 2, reused: 2, rebuilt: 0 },
        }],
      }),
    });
    await chooseFile();
    expect(document.body.textContent).toContain("预计复用 2 张，补建 0 张");
    expect(document.body.textContent).not.toContain(zh.KnowledgeBundle.imageRebuildCost);
    const reset = document.querySelector<HTMLButtonElement>("#knowledge-bundle-reset-vectors");
    await act(async () => reset!.click());
    expect(document.body.textContent).toContain("预计复用 0 张，补建 2 张");
    expect(document.body.textContent).toContain("已选择重置向量，涉及 2 张图片");
    expect(document.body.textContent).toContain(zh.KnowledgeBundle.imageRebuildCost);
  });

  it("does not offer a forced reset when every text-only source has compatible vectors", async () => {
    await mountDialog({
      transfer: decisionTransfer({
        sources: [
          { source_id: "src-a", name: "Alpha", vector_status: "compatible" },
          { source_id: "src-b", name: "Beta", vector_status: "compatible" },
          { source_id: "src-c", name: "Gamma", vector_status: "compatible" },
        ],
      }),
    });
    await chooseFile();

    expect(document.querySelector("#knowledge-bundle-reset-vectors")).toBeNull();
  });
});
