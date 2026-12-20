/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

import { DiagnosticsSettings } from "./diagnostics-settings";

const downloadLogs = vi.hoisted(() => vi.fn());
vi.mock("@/lib/auth", () => ({ getToken: () => "test-token" }));
vi.mock("./app-shell", () => ({
  useApp: () => ({ timezone: "UTC", diagnostics: { entries: [], downloadLogs } }),
}));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key, useLocale: () => "en-US" }));

const container = document.createElement("div");
const button = (text: string) => Array.from(container.querySelectorAll("button"))
  .find((b) => b.textContent === text)!;

afterEach(() => {
  container.remove();
  vi.unstubAllGlobals();
});

it("loads, refreshes and filters the history without hiding errors from the diagnostic export", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const entries = [
    { ts: "2025-01-02T03:04:05Z", source: "api", operation: "GET /test", code: "http_500", request_id: "abc" },
    { ts: "2025-01-02T03:04:05Z", source: "web", operation: "sse", code: "stream_interrupted", count: 3 },
  ];
  let resolve!: (response: Response) => void;
  const fetch = vi.fn()
    .mockImplementationOnce(() => new Promise<Response>((done) => { resolve = done; }))
    .mockResolvedValueOnce(Response.json(entries))
    .mockRejectedValueOnce(new Error("unavailable"));
  vi.stubGlobal("fetch", fetch);
  document.body.append(container);
  const root = createRoot(container);
  try {
    await act(async () => root.render(<DiagnosticsSettings />));
    expect(button("loading").disabled).toBe(true);
    await act(async () => resolve(Response.json([])));
    expect(container.textContent).toContain("noErrors");
    await act(async () => button("refresh").click());
    expect(container.querySelectorAll("details")).toHaveLength(2);
    const input = container.querySelector("input")!;
    const filter = (value: string) => act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, value);
      input.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await filter(container.querySelector("time")!.textContent!);
    const rows = container.querySelectorAll("details");
    expect(rows).toHaveLength(2);
    rows[1].open = true;
    await filter("stream_interrupted");
    expect(container.querySelector("details")).toBe(rows[1]);
    expect(container.querySelector("details")!.open).toBe(true);
    expect(container.textContent).toContain("×3");
    await filter("ABC");
    expect(container.querySelectorAll("details")).toHaveLength(1);
    expect(container.textContent).toContain("http_500");
    expect(container.querySelector("dd")!.textContent).toBe("abc");
    await act(async () => button("exportButton").click());
    expect(downloadLogs).toHaveBeenCalledWith(entries);
    await act(async () => button("refresh").click());
    expect(container.textContent).toContain("offline");
  } finally {
    await act(async () => root.unmount());
  }
});
