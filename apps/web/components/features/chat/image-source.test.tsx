/** @vitest-environment jsdom */
import * as React from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DetailPanelOutlet, DetailPanelProvider } from "@/components/features/detail-panel";
import { TooltipProvider } from "@/components/ui/tooltip";
import { api } from "@/lib/api";
import { notifyDocumentChanged } from "@/lib/document-events";
import { isPublishedAssetUrl } from "@/lib/image-source";
import type { ConversationMessage } from "@/lib/conversation-runtime";
import messages from "@/messages/zh-CN.json";
import { ConversationPanel } from "./conversation-panel";

const state = vi.hoisted(() => ({ messages: [] as ConversationMessage[] }));
vi.mock("next/navigation", () => ({ usePathname: () => "/chat/thread" }));
vi.mock("@/components/features/app-shell", () => ({
  useApp: () => ({ capabilities: { llm_configured: true }, timezone: "UTC" }),
}));
vi.mock("./conversation-provider", () => ({
  useConversationSession: () => ({ messages: state.messages, history: {}, run: null }),
  useConversationRuntime: () => ({ activate: vi.fn(), ensureHistory: vi.fn() }),
  useConversationComposer: () => ({ input: "", scoped: [], images: [], webEnabled: false }),
}));

const first = "/api/v1/sources/s/assets/doc.assets/images/a.png?publication=p";
const second = first.replace("a.png", "panel%2B1%20a.png");
const message: ConversationMessage = {
  id: "answer", threadId: "thread", role: "assistant", delivery: "persisted",
  content: `说明 [9]\n\n[![甲](${first})](${first})\n\n[查看图源](${second}#source)`,
  citations: [{
    n: 9, source_id: "s", chunk_id: "b", heading: "图示", score: 0, snippet: "",
    event_refs: [{ title: "普通事项" }],
    image_refs: [
      { image_url: first, match_kind: "similar", input_index: 1 },
      { image_url: second, match_kind: "partial_match", input_index: 2 },
    ],
  }],
  attachments: [], steps: [], createdAt: "2026-12-20T12:00:00Z",
};
const originalScroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
const scroll = vi.fn();
let container: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

function render(answer = message, sessionId = "session", additional: ConversationMessage[] = []) {
  state.messages = [answer, ...additional];
  return React.act(async () => root.render(
    <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={messages}>
      <TooltipProvider>
        <DetailPanelProvider>
          <ConversationPanel sessionId={sessionId} avatarNode={null} heroNode={null} emptyTitle="" emptyHint="" />
          <DetailPanelOutlet />
        </DetailPanelProvider>
      </TooltipProvider>
    </NextIntlClientProvider>,
  ));
}

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = () => "blob:image";
    static revokeObjectURL = vi.fn();
  });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { value: scroll, configurable: true });
  vi.spyOn(api, "listSources").mockResolvedValue([]);
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});
afterEach(async () => {
  await React.act(async () => root.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
  if (originalScroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", originalScroll);
  else delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
});

const pcdAnswer: ConversationMessage = {
  ...message,
  content: "| 工况 | 原页 |\n| --- | --- |\n| 4 | [9] |\n| 5 | [10] |",
  citations: [4, 5].map((row) => ({
    n: row + 5, source_id: "s", chunk_id: null, heading: `PCD-T1-FX5-B · 第 1 页 · 工况 ${row}`, score: 0,
    snippet: `(${row}) FX5 3.4`,
    pcd: { index_id: "sheet", code: "PCD-T1-FX5-B", filename: "sheet.pdf", page: 1, row_no: row },
  })),
};

async function pcdTab(label: string) {
  const tab = Array.from(container.querySelectorAll<HTMLButtonElement>("aside [role=tab]"))
    .find((button) => button.textContent === label)!;
  await React.act(async () => tab.dispatchEvent(new MouseEvent("mousedown", { bubbles: true, button: 0 })));
}

it("opens a saved PCD link in the detail panel and reads the same row's PDF and Markdown", async () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
  const preview = vi.spyOn(api, "pcdPage").mockResolvedValue(new Blob(["page"]));
  const fetchFile = vi.fn().mockResolvedValueOnce(new Response("%PDF-", { headers: { "Content-Type": "application/pdf" } }))
    .mockResolvedValueOnce(new Response("## 已发布的解析稿\n\n| 行 | 型号 | 实测值 |\n|---|---|---|\n| (4) | FX5 | 3.8 |\n| （4） | FX5 | 3.4 |"));
  vi.stubGlobal("fetch", fetchFile);
  await render(pcdAnswer);
  expect(preview).not.toHaveBeenCalled();
  const link = container.querySelector<HTMLButtonElement>("td button")!;
  expect(link.textContent).toBe("原页 [9]");
  await React.act(async () => link.click());
  expect(preview).toHaveBeenCalledWith("s", "sheet", 4, expect.any(AbortSignal));
  expect(document.querySelector('[role="dialog"]')).toBeNull();
  const panel = container.querySelector("aside")!;
  expect(panel.textContent).toContain("第 1 页 · 第 4 行");
  expect(panel.querySelector("img")?.src).toBe("blob:image");
  expect(fetchFile).not.toHaveBeenCalled();
  await React.act(async () => Array.from(panel.querySelectorAll("button"))
    .find((button) => button.textContent === messages.Pcd.fullPdf)!.click());
  expect(fetchFile.mock.calls[0][0]).toMatch(/\/s\/sheet\/rows\/4\/document\/pdf$/);
  expect(panel.querySelector("iframe")?.title).toBe("sheet.pdf");
  await pcdTab("Markdown");
  expect(fetchFile.mock.calls[1][0]).toMatch(/\/s\/sheet\/rows\/4\/document\/markdown$/);
  expect(panel.querySelectorAll("tr[data-pcd-match]")).toHaveLength(1);
  expect(panel.querySelector("tr[data-pcd-match] td:last-child")?.textContent).toBe("3.4");
  await React.act(async () => link.click());
  expect(container.querySelector("aside")).toBeNull();
  expect(URL.revokeObjectURL).toHaveBeenCalledTimes(2);
});

it("switches rows in place and never shows the old page for a stale PCD source-list link", async () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
  const preview = vi.spyOn(api, "pcdPage")
    .mockResolvedValueOnce(new Blob(["page"]))
    .mockRejectedValueOnce(new Error("replaced index"));
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("new publication", { status: 409 })));
  await render(pcdAnswer);
  await React.act(async () => container.querySelector<HTMLButtonElement>("td button")!.click());
  await React.act(async () => container.querySelector<HTMLButtonElement>("button[aria-expanded=false]")!.click());
  const links = container.querySelectorAll<HTMLButtonElement>("article button");
  await React.act(async () => links[1].click());
  expect(preview).toHaveBeenLastCalledWith("s", "sheet", 5, expect.any(AbortSignal));
  const panel = container.querySelector("aside")!;
  expect(panel.textContent).toContain("第 1 页 · 第 5 行");
  expect(panel.querySelector("img")).toBeNull();
  expect(panel.querySelector('[role="alert"]')?.textContent).toBe(messages.Pcd.unavailable);
  await pcdTab("Markdown");
  expect(panel.textContent).toContain(messages.Pcd.unavailable);
  expect(panel.textContent).not.toContain("new publication");
});

it("does not mark ambiguous rows or substitute the saved excerpt for missing Markdown", async () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
  vi.spyOn(api, "pcdPage").mockResolvedValue(new Blob(["page"]));
  const table = "| 行 | 型号 | 实测值 |\n|---|---|---|\n| (4) | FX5 | 3.4 |";
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(new Response(table + "\n\n" + table))
    .mockResolvedValueOnce(new Response("")));
  await render(pcdAnswer);
  const links = container.querySelectorAll<HTMLButtonElement>("td button");
  await React.act(async () => links[0].click());
  await pcdTab("Markdown");
  expect(container.querySelectorAll("aside tbody tr")).toHaveLength(2);
  expect(container.querySelector("aside [data-pcd-match]")).toBeNull();
  await React.act(async () => links[1].click());
  await pcdTab("Markdown");
  const active = container.querySelector("aside [role=tabpanel][data-state=active]");
  expect(active?.textContent).toContain(messages.DetailPanel.parsed.empty);
  expect(active?.textContent).not.toContain("FX5");
});

describe("saved text citations", () => {
  const citation = {
    n: 9, source_id: "s", chunk_id: "b", score: 1, source_name: "旧信源", heading: "维护记录",
    snippet: "当时保存的摘录 ![图](/image.png) <img src='/image.png'> [链接](https://example.org)…",
    event_refs: [{ title: "事件", content: "不能把事件摘要当作原文" }],
  };
  const answer = { ...message, content: "参见 [9]", citations: [citation] };
  const missing = () => Response.json(
    { error: { code: "not_found", message: "原文分块不存在", retryable: false } },
    { status: 404 },
  );
  const click = async (selector: string) => {
    await React.act(async () => container.querySelector<HTMLButtonElement>(selector)!.click());
  };

  it("labels a missing original and displays only the answer's own plain-text excerpt", async () => {
    const read = vi.fn(async () => missing());
    vi.stubGlobal("fetch", read);
    await render(answer);
    await click(".answer-prose button");
    const panel = container.querySelector("aside")!;
    expect(panel.querySelector('[role="status"] h3')?.textContent).toBe("历史摘录 [9]");
    expect(panel.textContent).toContain("原文不可用");
    expect(panel.textContent).toContain("旧信源");
    expect(panel.textContent).toContain("维护记录");
    expect(panel.querySelector("blockquote")?.textContent).toBe(citation.snippet);
    expect(panel.textContent).not.toContain("事件摘要");
    expect(panel.querySelector("a, img")).toBeNull();
    expect(read).toHaveBeenCalledTimes(1);
    await render({ ...answer, id: "another-message" });
    expect(container.querySelector("aside")).toBeNull();
  });

  it("switches saved excerpts when two references have the same original target", async () => {
    vi.stubGlobal("fetch", async () => missing());
    await render({
      ...answer, content: "参见 [9] 和 [10]",
      citations: [citation, { ...citation, n: 10, snippet: "另一条摘录 □cite□turn17view5" }],
    });
    await click(".answer-prose button");
    await click('button[title="展开引用"]');
    const actions = container.querySelectorAll<HTMLButtonElement>('button[title="查看原文"]');
    await React.act(async () => actions[1].click());
    expect(container.querySelector("aside blockquote")?.textContent).toBe("另一条摘录");
    expect(container.querySelector("aside h3")?.textContent).toBe("历史摘录 [10]");
  });

  it.each([
    ["  **维护记录** ", "# 维护记录", "维护记录"],
    ["  **维护记录** ", "第 2 节", "维护记录 · 第 2 节"],
  ])("deduplicates cleaned excerpt labels for %s and %s", async (source_name, heading, expected) => {
    vi.stubGlobal("fetch", async () => missing());
    await render({ ...answer, citations: [{ ...citation, source_name, heading }] });
    await click(".answer-prose button");
    const panel = container.querySelector("aside")!;
    expect(panel.querySelector("blockquote")?.previousElementSibling?.textContent).toBe(expected);
    expect(panel.querySelector("blockquote")?.textContent).toBe(citation.snippet);
  });

  it("keeps the reader across answers and refreshes it when the document changes", async () => {
    const other = {
      ...answer, id: "other", content: "另见 [9]",
      citations: [{ ...citation, heading: "旧标题", snippet: "另一条摘录", event_refs: [] }],
    };
    const original = (revision: string) => Response.json({
      content: `**完整原文 ${revision}**`, heading: "当前标题", source_name: "文档",
      formulas: { revision, labels: ["a", "b"] },
    });
    const read = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(original("v1"))
      .mockResolvedValueOnce(original("v1"))
      .mockResolvedValueOnce(original("v2"))
      .mockResolvedValueOnce(missing());
    vi.stubGlobal("fetch", read);
    const crop = vi.spyOn(api, "getFormulaImage").mockImplementation(() => new Promise(() => {}));
    await render(answer, "session", [other]);
    const buttons = container.querySelectorAll<HTMLButtonElement>(".answer-prose button");
    await React.act(async () => buttons[0].click());
    await click(`aside button[aria-label="${messages.DetailPanel.renderMode.raw}"]`);
    const reader = container.querySelector("aside pre")!;
    const picker = container.querySelector<HTMLSelectElement>("aside select")!;
    await React.act(async () => {
      picker.value = "2";
      picker.dispatchEvent(new Event("change", { bubbles: true }));
    });
    await click("aside button[aria-expanded=false]");
    expect(crop).toHaveBeenCalledWith("s", "b", 2, "v1", expect.any(AbortSignal));
    await React.act(async () => buttons[1].click());
    expect(read).toHaveBeenCalledTimes(1);
    expect(container.querySelector("aside .skeleton")).toBeNull();
    expect(container.querySelector("aside pre")).toBe(reader);
    expect(container.querySelector("aside select")).toBe(picker);
    expect(picker.value).toBe("2");
    expect(container.querySelector("aside button[aria-expanded=true]")).not.toBeNull();
    expect(container.querySelector("aside")?.textContent).not.toContain("事件摘要");
    expect(crop.mock.calls[0][4].aborted).toBe(false);
    await React.act(async () => notifyDocumentChanged("other", "d"));
    expect(read).toHaveBeenCalledTimes(1);
    await React.act(async () => notifyDocumentChanged("s", "unrelated"));
    expect(container.querySelector("aside select")).toBe(picker);
    expect(crop.mock.calls[0][4].aborted).toBe(false);
    await React.act(async () => notifyDocumentChanged("s", "d"));
    expect(container.querySelector("aside")?.textContent).toContain("完整原文 v2");
    expect(container.querySelector<HTMLSelectElement>("aside select")?.value).toBe("1");
    expect(crop.mock.calls[0][4].aborted).toBe(true);
    await React.act(async () => notifyDocumentChanged("s", "d"));
    expect(container.querySelector("aside blockquote")?.textContent).toBe("另一条摘录");
    await React.act(async () => buttons[1].click());
    expect(container.querySelector("aside")).toBeNull();
  });

  it.each([200, 404])("keeps the open %s result across a history reload without fetching again", async (status) => {
    const read = vi.fn(async () => status === 200 ? Response.json({ content: "完整原文" }) : missing());
    vi.stubGlobal("fetch", read);
    await render(answer);
    await click(".answer-prose button");
    await render(JSON.parse(JSON.stringify(answer)));
    expect(container.querySelector("aside")?.textContent).toContain(status === 200 ? "完整原文" : citation.snippet);
    expect(read).toHaveBeenCalledTimes(1);
  });

  it.each<[string, ConversationMessage, string?]>([
    ["session", answer, "other-session"],
    ["thread", { ...answer, threadId: "other-thread" }],
    ["role", { ...answer, role: "user" }],
    ["delivery", { ...answer, delivery: "complete" }],
    ["answer", { ...answer, content: "更新后的回答 [9]" }],
    ["citation", { ...answer, citations: [] }],
    ["source", { ...answer, citations: [{ ...citation, source_id: "other" }] }],
    ["excerpt", { ...answer, citations: [{ ...citation, snippet: "更新后的摘录" }] }],
    ["event", { ...answer, citations: [{ ...citation, event_refs: [] }] }],
  ])("closes a saved excerpt when its %s changes", async (_, next, sessionId) => {
    vi.stubGlobal("fetch", async () => missing());
    await render(answer);
    await click(".answer-prose button");
    expect(container.querySelector("aside blockquote")).not.toBeNull();
    await render(next, sessionId);
    expect(container.querySelector("aside")).toBeNull();
  });

  it("waits for the original and uses it in preference to the saved excerpt", async () => {
    let resolve!: (response: Response) => void;
    vi.stubGlobal("fetch", () => new Promise<Response>((done) => { resolve = done; }));
    await render(answer);
    await click(".answer-prose button");
    expect(container.querySelector("aside .skeleton")).not.toBeNull();
    expect(container.querySelector("aside blockquote")).toBeNull();
    await React.act(async () => resolve(Response.json({ content: "完整原文", source_name: "现有信源" })));
    expect(container.querySelector("aside")?.textContent).toContain("完整原文");
    expect(container.querySelector("aside")?.textContent).not.toContain("当时保存的摘录");
  });

  it.each([
    [403, "forbidden", false],
    [503, "unavailable", true],
    [404, "not_found", true],
    [404, "gateway", false],
  ])("preserves the original error for %s %s without substituting saved text", async (status, code, retryable) => {
    vi.stubGlobal("fetch", async () => Response.json(
      { error: { code, message: "服务错误", retryable } }, { status },
    ));
    await render(answer);
    await click(".answer-prose button");
    expect(container.querySelector("aside")?.textContent).toContain("服务错误");
    expect(container.querySelector("aside blockquote")).toBeNull();
  });

  it.each([
    { ...answer, delivery: "complete" as const },
    { ...answer, citations: [{ ...citation, snippet: " □cite□turn17view5 " }] },
  ])("requires a persisted answer with nonempty text", async (item) => {
    vi.stubGlobal("fetch", async () => missing());
    await render(item);
    await click(".answer-prose button");
    expect(container.querySelector("aside")?.textContent).toContain("原文分块不存在");
    expect(container.querySelector("aside blockquote")).toBeNull();
  });
});

describe("published image citations in saved answers", () => {
  it("accepts encoded filenames and rejects invalid published links", () => {
    expect(isPublishedAssetUrl(second, "s")).toBe(true);
    expect(isPublishedAssetUrl(first, "other")).toBe(false);
    for (const url of [
      first.replace("a.png", "a b.png"), first.replace("a.png", "%zz"),
      first.replace("a.png", "%2e%2e/a.png"), first.replace("=p", "=%20"),
      first.replace("=p", "=%00"), first.split("?")[0],
    ]) expect(isPublishedAssetUrl(url, "s")).toBe(false);
  });

  it("uses the selected image even when a late response targets another image in the same chunk", async () => {
    let resolveFirst!: (response: Response) => void;
    const reads: (string | null)[] = [];
    const chunk = (content: string) => Response.json({ content, heading: "原文", source_name: "文档" });
    vi.stubGlobal("fetch", async (path: string) => {
      const url = new URL(path, "http://localhost");
      if (!url.pathname.endsWith("/sources/s/chunks/b")) return new Response("image");
      const target = url.searchParams.get("image_url");
      reads.push(target);
      if (target === first) return new Promise<Response>((resolve) => { resolveFirst = resolve; });
      return target ? chunk(`![甲](${first})\n\n![乙](${second})`) : chunk("原文正文");
    });
    await render();
    const buttons = [...container.querySelectorAll<HTMLButtonElement>(".answer-prose button")];
    expect(buttons.map((button) => button.textContent)).toEqual(["9", "", "第 1 张图候选图原文 [9]", "第 2 张图局部匹配图原文 [9]"]);
    expect(container.querySelector("button button, a button")).toBeNull();
    await React.act(async () => buttons[2].click());
    expect(container.querySelector("aside .skeleton")).not.toBeNull();
    await React.act(async () => buttons[3].click());
    await React.act(async () => resolveFirst(chunk("错误的迟到结果")));
    expect(container.querySelector("aside")?.textContent).not.toMatch(/普通事项|错误的迟到结果/);
    const target = container.querySelector('aside img[data-image-target="true"]');
    expect(target?.getAttribute("alt")).toBe("乙");
    target?.dispatchEvent(new Event("load"));
    expect(scroll).toHaveBeenCalledWith({ block: "center" });
    await React.act(async () => buttons[0].click());
    expect(container.querySelector("aside")?.textContent).toContain("普通事项");
    expect(reads).toEqual([first, second, null]);
  });

  it("shows an expired source without falling back to the current publication", async () => {
    const read = vi.fn(async () => Response.json({ error: { code: "not_found" } }, { status: 404 }));
    vi.stubGlobal("fetch", read);
    await render({
      ...message, content: `[查看图源](${first}#source)`,
      citations: [{ ...message.citations[0], snippet: "不应代替失效的图片" }],
    });
    await React.act(async () => container.querySelector<HTMLButtonElement>(".answer-prose button")!.click());
    expect(container.querySelector("aside")?.textContent).toContain(messages.DetailPanel.chunk.imageExpired);
    expect(container.querySelector("aside blockquote")).toBeNull();
    expect(read).toHaveBeenCalledTimes(1);
  });

  it("highlights only the image resolved by the server after a snapshot restore", async () => {
    const resolved = first.replace("=p", "=restored");
    vi.stubGlobal("fetch", async (path: string) => {
      const url = new URL(path, "http://localhost");
      if (!url.pathname.endsWith("/sources/s/chunks/b")) return new Response("image");
      expect(url.searchParams.get("image_url")).toBe(first);
      return Response.json({
        content: `![旧](${first})\n\n![已恢复](${resolved})`, image_url: resolved,
        heading: "原文", source_name: "文档",
      });
    });
    await render({ ...message, content: `[查看图源](${first}#source)` });
    await React.act(async () => container.querySelector<HTMLButtonElement>(".answer-prose button")!.click());
    const targets = container.querySelectorAll("aside img[data-image-target]");
    expect(targets).toHaveLength(1);
    expect(targets[0].getAttribute("alt")).toBe("已恢复");
  });

  it("keeps a single source action per URL when explicit links and embeds are repeated", async () => {
    const fetchImage = vi.fn(async () => new Response("image"));
    vi.stubGlobal("fetch", fetchImage);
    const answer = {
      ...message,
      content: [
        `[查看图源](${first}#source)`, `![甲](${first})`, `[再次查看](${first}#source)`,
        `[![乙](${second})](${second}#source)`, `![乙](${second})`,
      ].join("\n\n"),
    };
    await render(answer);
    await render({ ...answer, citations: [...answer.citations] });
    expect(fetchImage).toHaveBeenCalledTimes(2);
    const actions = [...container.querySelectorAll(".answer-prose button")].filter((node) => node.textContent);
    expect(actions.map((button) => button.textContent)).toEqual(["第 1 张图候选图原文 [9]", "第 2 张图局部匹配图原文 [9]"]);
    expect(container.querySelectorAll(".answer-prose img")).toHaveLength(3);
    expect(container.querySelector("button button, a button")).toBeNull();
  });

  it("requires an exact published URL, ignores code and retains distinct input numbers for a shared image", async () => {
    vi.stubGlobal("fetch", async () => new Response("image"));
    const ref = message.citations[0];
    const citations = [{ ...ref, image_refs: [...ref.image_refs!, { image_url: first, match_kind: "exact", input_index: 4 }] }];
    await render({
      ...message, citations,
      content: `![甲](${first})\n\n![旧](${first}ast)\n\n\`![示例](${second})\`\n\n[查看图源](${second}ast#source)`,
    });
    const controls = [...container.querySelectorAll(".answer-prose button")];
    expect(controls.map((button) => button.textContent)).toEqual(["第 1 张图候选图原文 [9]", "第 4 张图图片原文 [9]"]);
    expect(container.textContent).toContain(messages.Markdown.imageSourceUnavailable);
    await render({ ...message, citations: [ref, { ...ref, n: 10, chunk_id: "conflicting" }], content: `![甲](${first})` });
    expect(container.querySelector(".answer-prose button")).toBeNull();
  });
});
