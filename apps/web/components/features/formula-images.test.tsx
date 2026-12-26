/** @vitest-environment jsdom */
import { act } from "react";
import { createRoot } from "react-dom/client";
import { afterEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import { FormulaImages } from "./formula-images";

vi.mock("@/lib/api", () => ({ api: { getFormulaImage: vi.fn() }, ApiError: class extends Error {} }));
vi.mock("next-intl", () => ({ useTranslations: () => (key: string) => key }));

const read = vi.mocked(api.getFormulaImage);
let root: ReturnType<typeof createRoot>;
afterEach(async () => {
  await act(async () => root.unmount());
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

it("reads only a chosen formula, cancels stale requests and releases the image on close", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  const revoke = vi.fn();
  vi.stubGlobal("URL", { createObjectURL: () => "blob:crop", revokeObjectURL: revoke });
  read.mockImplementationOnce(() => new Promise(() => {}))
    .mockRejectedValueOnce(new Error("not available"))
    .mockResolvedValueOnce(new Blob(["image"], { type: "image/png" }));
  const node = document.createElement("div");
  root = createRoot(node);
  const render = (labels: string[]) => act(async () => {
    root.render(<FormulaImages sourceId="s" chunkId="c" revision="rev" labels={labels} />);
  });
  await render([]);
  expect(node.textContent).toBe("");
  await render(["1-1", "1-2"]);
  const choose = async (value: string) => act(async () => {
    const select = node.querySelector("select")!;
    select.value = value;
    select.dispatchEvent(new Event("change", { bubbles: true }));
  });
  await choose("2");
  expect(read).not.toHaveBeenCalled();
  const toggle = node.querySelector("button")!;
  await act(async () => toggle.click());
  expect(node.querySelector('[role="status"]')).toBeTruthy();
  expect(read).toHaveBeenCalledWith("s", "c", 2, "rev", expect.any(AbortSignal));
  await choose("1");
  expect(read.mock.calls[0][4].aborted).toBe(true);
  expect(node.querySelector('[role="alert"]')?.textContent).toContain("formulaUnavailable");
  await act(async () => node.querySelector<HTMLButtonElement>('[role="alert"] button')!.click());
  expect(read.mock.calls.map((call) => call[2])).toEqual([2, 1, 1]);
  expect(node.querySelector("img")?.getAttribute("src")).toBe("blob:crop");
  await act(async () => toggle.click());
  expect(node.querySelector("img")).toBeNull();
  expect(revoke).toHaveBeenCalledWith("blob:crop");
});
