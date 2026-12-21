/** @vitest-environment jsdom */
import * as React from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { DetailPanelOutlet, DetailPanelProvider } from "@/components/features/detail-panel";
import { TooltipProvider } from "@/components/ui/tooltip";
import { api } from "@/lib/api";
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

function render(answer = message) {
  state.messages = [answer];
  return React.act(async () => root.render(
    <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={messages}>
      <TooltipProvider>
        <DetailPanelProvider>
          <ConversationPanel sessionId="session" avatarNode={null} heroNode={null} emptyTitle="" emptyHint="" />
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
  if (originalScroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", originalScroll);
  else delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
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
    const read = vi.fn(async () => new Response("", { status: 404 }));
    vi.stubGlobal("fetch", read);
    await render({ ...message, content: `[查看图源](${first}#source)` });
    await React.act(async () => container.querySelector<HTMLButtonElement>(".answer-prose button")!.click());
    expect(container.querySelector("aside")?.textContent).toContain(messages.DetailPanel.chunk.imageExpired);
    expect(read).toHaveBeenCalledTimes(1);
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
