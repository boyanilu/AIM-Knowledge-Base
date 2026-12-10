/** @vitest-environment jsdom */

import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import messages from "@/messages/zh-CN.json";
import { api } from "@/lib/api";
import type { KnowledgeMcpDescriptor } from "@/lib/types";
import { McpServiceSettings } from "./mcp-service-settings";

vi.mock("@/lib/auth", () => ({ getToken: () => null }));
vi.mock("@/components/features/copy-button", () => ({
  CopyButton: ({ text }: { text: string }) => <button data-copy={text}>复制配置</button>,
}));

const descriptor: KnowledgeMcpDescriptor = {
  name: "知识库",
  scope: "knowledge_base",
  source_count: 1,
  tools: ["search"],
  tool_details: [{ name: "search", label: "语义检索", description: "检索资料" }],
  http: {
    transport: "streamable-http",
    url: "http://localhost:8000/mcp/",
    headers: {},
    note: "HTTP 连接说明",
  },
  stdio: {
    command: "python",
    args: ["-m", "sag_api.mcp.server"],
    env: {},
    note: "设置 SAG_MCP_SOURCE_ID 可限定单个信源。",
  },
};

beforeEach(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;
  vi.restoreAllMocks();
  vi.spyOn(api, "knowledgeMcp").mockResolvedValue(descriptor);
});

afterEach(() => {
  document.body.replaceChildren();
  vi.restoreAllMocks();
});

async function mount() {
  const container = document.createElement("div");
  document.body.append(container);
  const root = createRoot(container);
  await act(async () => {
    root.render(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <McpServiceSettings />
      </NextIntlClientProvider>,
    );
  });
  return { container, root };
}

async function unmount(root: Root, container: HTMLElement) {
  await act(async () => root.unmount());
  container.remove();
}

it("hides internal stdio details without changing the copied configuration", async () => {
  const mounted = await mount();
  try {
    const stdio = [...mounted.container.querySelectorAll("button")]
      .find((button) => button.textContent?.includes("本地命令"));
    expect(stdio).not.toBeUndefined();
    await act(async () => stdio?.click());

    expect(mounted.container.textContent).toContain("本地命令配置已准备好");
    expect(mounted.container.textContent).not.toContain("sag_api.mcp.server");
    expect(mounted.container.textContent).not.toContain("SAG_MCP_SOURCE_ID");

    const copy = mounted.container.querySelector("[data-copy]");
    expect(copy?.getAttribute("data-copy")).toBe(JSON.stringify({
      mcpServers: {
        knowledge: { command: "python", args: ["-m", "sag_api.mcp.server"] },
      },
    }, null, 2));

    const createObjectURL = vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:stdio");
    const revokeObjectURL = vi.spyOn(URL, "revokeObjectURL");
    const anchorClick = vi.spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => undefined);
    const appendChild = vi.spyOn(document.body, "appendChild");
    const download = [...mounted.container.querySelectorAll("button")]
      .find((button) => button.textContent?.includes("下载 stdio 配置"));
    expect(download).not.toBeUndefined();
    await act(async () => download?.click());

    expect(anchorClick).toHaveBeenCalledOnce();
    expect(createObjectURL).toHaveBeenCalledOnce();
    expect(appendChild).toHaveBeenCalledWith(expect.objectContaining({
      download: "knowledge-mcp-stdio.json",
      href: "blob:stdio",
    }));
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:stdio");
  } finally {
    await unmount(mounted.root, mounted.container);
  }
});
