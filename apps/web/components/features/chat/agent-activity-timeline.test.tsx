/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";
import english from "@/messages/en-US.json";
import chinese from "@/messages/zh-CN.json";
import { AgentActivityTimeline, type AgentActivityStep } from "./agent-activity-timeline";

async function render(step: AgentActivityStep, locale: "en-US" | "zh-CN" = "en-US", expanded = false) {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  const messages = locale === "zh-CN" ? chinese : english;
  await act(async () => root.render(
    <NextIntlClientProvider locale={locale} messages={messages}>
      <AgentActivityTimeline steps={[step]} collapsed={!expanded} />
    </NextIntlClientProvider>,
  ));
  if (expanded) {
    const tool = [...container.querySelectorAll("button")].find((button) =>
      button.textContent?.includes(messages.AgentActivity.tools.searchContext),
    );
    await act(async () => tool!.click());
  }
  const text = container.textContent;
  await act(async () => root.unmount());
  return text;
}
const retrieval_stats = { requested_strategy: "multi_jev", effective_strategy: "multi_jev", fallback_used: true, ranking: { method: "jev", fallback_reason: "synthetic_provider_failure" } };

describe("chat retrieval execution status", () => {
  it.each(["zh-CN", "en-US"] as const)("labels only directly linked image passages in %s", async (locale) => {
    const text = await render({
      kind: "tool", step: 1, name: "search_context",
      details: { matches: [
        { heading: "figure", score: 0, score_source: "image_reference" },
        { heading: "legacy", score: 0 },
        { heading: "ranked", score: 0.826, score_source: "jev" },
      ] },
    }, locale, true);
    expect(text).toContain(locale === "zh-CN" ? "figure图片原文" : "figureImage source passage");
    expect(text).toContain("legacy0.000");
    expect(text).toContain("ranked0.826");
  });

  it("shows coarse JEV fallback even when the activity trace is collapsed", async () => {
    const text = await render({ kind: "tool", step: 1, name: "search_context", status: "done", details: { retrieval_stats } });
    expect(text).toContain("JEV reranking did not complete");
    expect(text).toContain("Actual: Coarse ranking");
    expect(text).not.toContain("synthetic_provider_failure");
  });
  it("leaves successful JEV traces free of fallback notices", async () => {
    const text = await render({ kind: "tool", step: 1, name: "search_context", status: "done", details: { retrieval_stats: { requested_strategy: "multi_jev", effective_strategy: "multi_jev", ranking: { method: "jev", fallback_reason: null } } } });
    expect(text).not.toContain("JEV reranking did not complete");
  });
});
