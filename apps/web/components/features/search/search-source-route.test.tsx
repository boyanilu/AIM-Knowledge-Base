/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { notifySourceProvisioned } from "@/lib/document-events";
import type { SearchResponse, Source } from "@/lib/types";
import { TooltipProvider } from "@/components/ui/tooltip";
import { StorageBootstrapGate } from "@/components/features/storage-bootstrap-gate";
import messages from "@/messages/zh-CN.json";
import { SearchPanel } from "./search-panel";
import { SearchProvider, useSearchWorkspace } from "./search-provider";

vi.mock("@/components/features/app-shell", () => ({
  useApp: () => ({ capabilities: { image_embedding_enabled: true } }),
}));
vi.mock("@/components/features/detail-panel", () => ({ useDetailPanel: () => ({ open: vi.fn() }) }));

const source = (id: string) => ({ id, name: "Source " + id, status: "active" } as Source);
const result = (query: string): SearchResponse => ({
  query, sections: [], events: [], entities: [], relations: [], source_hits: [],
  summary: "", exploration_id: null, stats: {},
});
let workspace!: ReturnType<typeof useSearchWorkspace>;
let host: HTMLDivElement;
let root: ReturnType<typeof createRoot>;

function Probe() {
  workspace = useSearchWorkspace();
  return null;
}

function visit(id: string, query = "") {
  return act(async () => root.render(
    <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={messages}>
      <TooltipProvider>
        <SearchProvider defaultStrategy="vector">
          <Probe />
          <SearchPanel initialSourceId={id} initialQuery={query} showRecentActivity={false} />
        </SearchProvider>
      </TooltipProvider>
    </NextIntlClientProvider>,
  ));
}

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.spyOn(api, "listSources").mockResolvedValue([source("A")]);
  vi.spyOn(api, "streamGlobalSearch").mockImplementation(async ({ query }) => result(query));
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});

afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it.each([true, false])("loads a newly provisioned scope before the first search (event=%s)", async (notify) => {
  await visit("A", "first");
  expect(workspace.result?.query).toBe("first");
  vi.mocked(api.listSources).mockResolvedValue([source("A"), source("B")]);
  if (notify) await act(async () => notifySourceProvisioned());
  await visit("B");
  expect(workspace.scoped).toEqual([{ id: "B", name: "Source B" }]);
  expect(workspace.result).toBeNull();
  await act(async () => host.querySelector<HTMLButtonElement>('button[type="submit"]')!.click());
  expect(vi.mocked(api.streamGlobalSearch).mock.calls.map(([body]) => body.source_ids)).toEqual([["A"], ["B"]]);
});

it("retries an unresolved link without searching all sources", async () => {
  await visit("B", "draft");
  expect(host.querySelector('[role="alert"]')?.textContent).toContain("B");
  expect(api.streamGlobalSearch).not.toHaveBeenCalled();
  vi.mocked(api.listSources).mockResolvedValue([source("B")]);
  await act(async () => host.querySelector<HTMLButtonElement>('[role="alert"] button')!.click());
  expect(api.streamGlobalSearch).toHaveBeenCalledOnce();
  expect(vi.mocked(api.streamGlobalSearch).mock.calls[0][0].source_ids).toEqual(["B"]);
});

it("discards late results from a previous scope", async () => {
  vi.mocked(api.listSources).mockResolvedValue([source("A"), source("B")]);
  let resolveOld!: (response: SearchResponse) => void;
  vi.mocked(api.streamGlobalSearch).mockReturnValueOnce(new Promise((resolve) => { resolveOld = resolve; }));
  await visit("A", "first");
  await visit("B", "second");
  await act(async () => resolveOld(result("first")));
  expect(workspace.result?.query).toBe("second");
  expect(workspace.scoped[0].id).toBe("B");
});

it("ignores a late image upload without disturbing the next scope's search or upload", async () => {
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = vi.fn(() => "blob:preview");
    static revokeObjectURL = vi.fn();
  });
  vi.mocked(api.listSources).mockResolvedValue([source("A"), source("B")]);
  type Upload = Awaited<ReturnType<typeof api.uploadAttachment>>;
  const old = Promise.withResolvers<Upload>();
  const current = Promise.withResolvers<Upload>();
  vi.spyOn(api, "uploadAttachment").mockReturnValueOnce(old.promise).mockReturnValueOnce(current.promise);
  const pick = (name: string) => act(async () => {
    const input = host.querySelector<HTMLInputElement>('input[type="file"]')!;
    const file = new File(["image"], name, { type: "image/png" });
    Object.defineProperty(input, "files", { configurable: true, value: [file] });
    input.dispatchEvent(new Event("change", { bubbles: true }));
  });

  await visit("A", "first");
  await pick("a.png");
  await visit("B", "second");
  await pick("b.png");
  await act(async () => old.resolve({ id: "old", name: "a.png", media_type: "image/png" }));
  expect(api.streamGlobalSearch).toHaveBeenCalledTimes(2);
  expect(workspace.result?.query).toBe("second");
  expect(workspace.imageAttachment).toBeNull();
  expect(URL.createObjectURL).not.toHaveBeenCalled();
  expect(host.querySelector<HTMLButtonElement>('button[type="submit"]')?.disabled).toBe(true);

  await act(async () => current.resolve({ id: "current", name: "b.png", media_type: "image/png" }));
  expect(vi.mocked(api.streamGlobalSearch).mock.calls[2][0]).toMatchObject({
    query: "second", source_ids: ["B"], image_attachment_id: "current",
  });
});

it("does not widen a blank explicit source to a global search", async () => {
  await visit("  ", "draft");
  expect(host.querySelector('[role="alert"]')).not.toBeNull();
  expect(api.streamGlobalSearch).not.toHaveBeenCalled();
});

it("restores edits after an edition outage without re-running the URL query", async () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
  vi.spyOn(api, "storageBootstrap").mockResolvedValue({
    phase: "ready", detected_version: null, target_version: "test", choices: [],
    stage: null, error: null, recoverable: false, runtime_ready: true,
  });
  const healthy = () => Response.json({ status: "ok", edition: "b", features: [] });
  vi.spyOn(globalThis, "fetch").mockResolvedValueOnce(healthy())
    .mockResolvedValueOnce(new Response(null, { status: 503 })).mockResolvedValueOnce(healthy());
  const render = (locale: "zh-CN" | "en-US") => act(async () => root.render(
    <NextIntlClientProvider locale={locale} timeZone="UTC" messages={messages}>
      <StorageBootstrapGate>
        <TooltipProvider>
          <SearchProvider defaultStrategy="vector" draftOwner="same-user">
            <Probe />
            <SearchPanel initialSourceId="A" initialQuery="first" showRecentActivity={false} />
          </SearchProvider>
        </TooltipProvider>
      </StorageBootstrapGate>
    </NextIntlClientProvider>,
  ));
  await render("zh-CN");
  await act(async () => workspace.setQuery("Unsent edits"));
  await render("en-US");
  expect(host.querySelector("form")).toBeNull();
  await act(async () => host.querySelector("button")!.click());
  expect(workspace.query).toBe("Unsent edits");
  expect(workspace.scoped.map((item) => item.id)).toEqual(["A"]);
  expect(api.streamGlobalSearch).toHaveBeenCalledOnce();
});
