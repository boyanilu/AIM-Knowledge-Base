/** @vitest-environment jsdom */

import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import messages from "@/messages/zh-CN.json";
import { api } from "@/lib/api";
import type { Binding } from "@/lib/types";
import { McpSettingsCard } from "./mcp-settings-card";

const agent = vi.hoisted(() => ({ id: "agent-1" }));
vi.mock("@/components/features/app-shell", () => ({
  useApp: () => ({ agent }),
}));

const binding: Binding = {
  id: "binding-1",
  target_type: "mcp_server",
  target_id: "filesystem",
  config: { name: "filesystem" },
};

beforeEach(() => {
  (globalThis as typeof globalThis & { IS_REACT_ACT_ENVIRONMENT: boolean })
    .IS_REACT_ACT_ENVIRONMENT = true;
  vi.restoreAllMocks();
  vi.spyOn(api, "listBindings").mockResolvedValue([binding]);
  vi.spyOn(api, "removeBinding").mockResolvedValue({ ok: true });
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
        <McpSettingsCard />
      </NextIntlClientProvider>,
    );
  });
  return { container, root };
}

async function unmount(root: Root, container: HTMLElement) {
  await act(async () => root.unmount());
  container.remove();
}

it("restores adding services while preserving unmount for existing bindings", async () => {
  const mounted = await mount();
  try {
    expect(mounted.container.textContent).toContain("filesystem");
    expect(mounted.container.textContent).toContain("添加服务");

    const remove = mounted.container.querySelector<HTMLButtonElement>(
      'button[aria-label="卸载 filesystem"]',
    );
    expect(remove).not.toBeNull();
    await act(async () => remove?.click());
    expect(api.removeBinding).toHaveBeenCalledWith("agent-1", "binding-1");
  } finally {
    await unmount(mounted.root, mounted.container);
  }
});
