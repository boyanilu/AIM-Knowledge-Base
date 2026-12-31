/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";

import { OctxExportProvider } from "@/components/features/octx-export-provider";
import { TooltipProvider } from "@/components/ui/tooltip";
import messages from "@/messages/zh-CN.json";
import SourceDetailPage from "./page";

vi.mock("next/navigation", () => ({
  useParams: () => ({ id: "source-1" }),
  useRouter: () => ({ replace: vi.fn() }),
}));

it("offers a retry when only the first document request fails", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  let reads = 0;
  vi.stubGlobal("fetch", async (url: string) => {
    if (url.endsWith("/documents")) {
      return ++reads === 1
        ? Response.json({ detail: "Documents unavailable" }, { status: 503 })
        : Response.json([]);
    }
    if (url.endsWith("/sources/source-1")) {
      return Response.json({
        id: "source-1", name: "Reports", connector_kind: "file_upload",
        document_count: 0, chunk_count: 0, event_count: 0,
      });
    }
    throw new Error(url);
  });
  const host = document.createElement("div");
  const root = createRoot(host);
  try {
    await act(async () => root.render(
      <NextIntlClientProvider locale="zh-CN" timeZone="UTC" messages={messages}>
        <TooltipProvider><OctxExportProvider><SourceDetailPage /></OctxExportProvider></TooltipProvider>
      </NextIntlClientProvider>,
    ));
    expect(host.querySelector('[role="alert"]')?.textContent).toBeTruthy();
    const retry = host.querySelector("button")!;
    expect(retry.textContent).toBe(messages.Knowledge.retry);
    await act(async () => retry.click());
    expect(reads).toBe(2);
    expect(host.querySelector('[role="alert"]')).toBeNull();
    expect(host.querySelector("h1")?.textContent).toBe("Reports");
  } finally {
    await act(async () => root.unmount());
    vi.unstubAllGlobals();
  }
});
