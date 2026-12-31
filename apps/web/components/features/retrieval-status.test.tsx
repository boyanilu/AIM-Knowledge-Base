/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";
import messages from "@/messages/en-US.json";
import { RetrievalStatus } from "./retrieval-status";

async function render(stats: Record<string, unknown>) {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  await act(async () => root.render(<NextIntlClientProvider locale="en-US" messages={messages}><RetrievalStatus stats={stats} requestedStrategy="multi_jev" /></NextIntlClientProvider>));
  const text = container.textContent;
  await act(async () => root.unmount());
  return text;
}

describe("retrieval execution status", () => {
  it("keeps successful JEV results free of fallback warnings", async () => {
    expect(await render({ requested_strategy: "multi_jev", effective_strategy: "multi_jev", ranking: { method: "jev", fallback_reason: null } })).toBe("");
  });
  it("does not call a same-profile coarse fallback successful JEV reranking", async () => {
    const text = await render({ requested_strategy: "multi_jev", effective_strategy: "multi_jev", fallback_used: true, ranking: { method: "jev", fallback_reason: "timeout" } });
    expect(text).toContain("JEV reranking did not complete");
    expect(text).toContain("coarse ranking");
  });
  it("shows actual execution separately from the requested mode", async () => {
    const text = await render({ requested_strategy: "multi_jev", effective_strategy: "vector" });
    expect(text).toContain("Requested: JEV reranking");
    expect(text).toContain("Actual: Fast (vector)");
  });
  it("surfaces per-source fallback and partial results", async () => {
    const text = await render({ partial: true, source_stats: { first: { ranking: { method: "jev", fallback_reason: "service_error" } } } });
    expect(text).toContain("JEV reranking did not complete");
    expect(text).toContain("Partial results");
  });
  it("distinguishes coarse LLM ranking from successful ranking and vector fallback", async () => {
    const stats = { requested_strategy: "multi", effective_strategy: "multi" };
    const ranking = { method: "llm", fallback_reason: "ranking_timeout" };
    expect(await render({ ...stats, ranking: { method: "llm", fallback_reason: null } })).toBe("");
    const single = await render({ ...stats, ranking, fallback_used: true });
    expect(single).toContain("Actual: Coarse ranking");
    expect(single).toContain("LLM reranking did not complete");
    const ranked = { effective_strategy: "multi", fallback_used: false };
    const coarse = { effective_strategy: "multi", fallback_used: true, fallback_reason: "ranking_timeout" };
    const vector = { effective_strategy: "vector", fallback_used: true, fallback_reason: "timeout" };
    const mixed = await render({ ...stats, ranking, source_stats: { ranked, coarse } });
    expect(mixed).toContain("Actual: Precise + Coarse ranking");
    expect(mixed).not.toContain("vector search");
    const partialVector = await render({ ...stats, fallback_used: true, source_stats: { ranked, vector } });
    expect(partialVector).toContain("Some sources used vector search.");
    expect(partialVector).not.toContain("LLM reranking");
  });
  it("describes mixed vector fallback in either source order", async () => {
    const fast = { effective_strategy: "multi_es_fast" };
    const vector = { effective_strategy: "vector", fallback_used: true, fallback_reason: "empty_results" };
    const stats = { requested_strategy: "multi_es_fast", effective_strategy: "multi_es_fast", fallback_used: true };
    const first = await render({ ...stats, source_stats: { fast, vector } });
    expect(first).toEqual(await render({ ...stats, source_stats: { vector, fast } }));
    expect(first).toContain("Some sources used vector search.");
    expect(first).toContain(" + Fast (vector)");
    const all = await render({ ...stats, effective_strategy: "vector", source_stats: { a: vector, b: vector } });
    expect(all).toContain("Actual: Fast (vector)");
    expect(all).not.toContain("Some sources");
    const failed = await render({ ...stats, partial: true, source_stats: { fast, b: { status: "failed" } } });
    expect(failed).toContain("Partial results");
    expect(failed).not.toContain("Some sources");
  });
});
