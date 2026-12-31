/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { expect, it, vi } from "vitest";
import { api } from "@/lib/api";
import type { SearchStrategyDisabledMap } from "@/lib/retrieval-config";
import messages from "@/messages/en-US.json";
import { RetrievalTestDialog } from "./retrieval-test-dialog";
import { SearchProvider, useSearchWorkspace } from "./search/search-provider";

let disabled: SearchStrategyDisabledMap = {};
vi.mock("@/components/features/app-shell", () => ({
  useApp: () => ({ capabilities: { search_strategies_disabled: disabled } }),
}));

function Strategy() {
  const { strategy, defaultStrategy } = useSearchWorkspace();
  return <output>{strategy}/{defaultStrategy}</output>;
}

it("uses vector search and exits comparison when the storage loses lexical search", async () => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  const container = document.createElement("div");
  const root = createRoot(container);
  const render = () => act(async () => root.render(
    <NextIntlClientProvider locale="en-US" messages={messages}>
      <SearchProvider defaultStrategy="multi" disabledMap={disabled}><Strategy /></SearchProvider>
      <RetrievalTestDialog open sourceId="source" sourceName="Test" onOpenChange={vi.fn()} />
    </NextIntlClientProvider>,
  ));
  try {
    await render();
    expect(container.textContent).toBe("multi/multi");
    const toggle = document.querySelector<HTMLButtonElement>("#rt-compare")!;
    await act(async () => toggle.click());
    expect(toggle.getAttribute("aria-checked")).toBe("true");
    const missing = { reason: "vector_provider_lacks_lexical", message: "Lexical search required" };
    disabled = { multi: missing, multi_es_fast: missing, multi_jev: missing };
    await render();
    expect(container.textContent).toBe("vector/vector");
    expect(toggle.disabled).toBe(true);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(document.querySelector("#rt-a-select")).toBeNull();
    const query = document.querySelector<HTMLInputElement>("#rt-q")!;
    const submit = document.querySelector<HTMLButtonElement>('button[type="submit"]')!;
    vi.spyOn(api, "globalSearch").mockResolvedValue({
      query: "test", sections: [], events: [], entities: [], relations: [], source_hits: [],
      summary: "", exploration_id: null, stats: {},
    });
    const compare = vi.spyOn(api, "evalCompare").mockImplementation(() => new Promise(() => {}));
    await act(async () => {
      Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(query, "test");
      query.dispatchEvent(new Event("input", { bubbles: true }));
    });
    await act(async () => submit.click());
    expect(document.body.textContent).toContain(messages.RetrievalTest.empty);
    disabled = {};
    await render();
    expect(toggle.disabled).toBe(false);
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(document.body.textContent).toContain(messages.RetrievalTest.empty);
    await act(async () => toggle.click());
    await act(async () => submit.click());
    const pair = compare.mock.calls[0][0].strategies;
    expect(new Set(pair).size).toBe(2);
    for (const strategy of pair) expect(["vector", "multi", "multi_es_fast", "multi_jev"]).toContain(strategy);
  } finally {
    await act(async () => root.unmount());
    vi.restoreAllMocks();
    disabled = {};
    vi.unstubAllGlobals();
  }
});
