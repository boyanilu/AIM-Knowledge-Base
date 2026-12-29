/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";
import english from "@/messages/en-US.json";
import chinese from "@/messages/zh-CN.json";
import type { Citation } from "@/lib/types";
import { AgentActivityTimeline, type AgentActivityStep } from "./agent-activity-timeline";

async function render(
  step: AgentActivityStep, locale: "en-US" | "zh-CN" = "en-US", expanded = false,
  citations?: Citation[],
) {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  const container = document.createElement("div");
  const root = createRoot(container);
  const messages = locale === "zh-CN" ? chinese : english;
  await act(async () => root.render(
    <NextIntlClientProvider locale={locale} messages={messages}>
      <AgentActivityTimeline steps={[step]} collapsed={!expanded} citations={citations} />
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
  it("does not surface disabled tools from saved activity", async () => {
    expect(await render({ kind: "tool", step: 1, name: "search_pcd_conditions" })).toBe("");
  });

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
    expect(text).not.toMatch(/\[\d+\]/);
  });

  it("separates route hits from filtered candidates and only shows confirmed citation numbers", async () => {
    const image_url = "/api/v1/sources/kb/assets/doc.assets/images/fig.png?publication=pub";
    const step: AgentActivityStep = {
      kind: "tool", step: 1, name: "search_context", count: 0,
      details: {
        image_mode: "image_text", output_preview: "raw tool output",
        image_count: 2,
        image_routes: { image_only: { count: 8 }, image_text: { count: 0, error: "timeout" } },
        image_matches: [
          { rank: 1, image_url, context_status: "chunk", match_kind: "exact", caption: "Figure A" },
          { rank: 2, n: 8, context_status: "ambiguous", match_kind: "unknown", filename: "paper.pdf", reason: "query_pixel_limit" },
        ],
      },
    };
    const live = await render(step, "en-US", true);
    expect(live).toContain("Image only retrieved 8 images");
    expect(live).toContain("Image and text retrieved 0 images · Image retrieval timed out");
    expect(live).toContain("2 candidate images after filtering");
    expect(live).toContain("Identical pixels · Figure A");
    expect(live).toContain("Unverified · paper.pdf · Image exceeds the pixel limit · Multiple possible source passages");
    expect(live).not.toMatch(/Answer cited|raw tool output|\[[-\d]+\]/);
    const saved = await render(step, "en-US", true, [{
      n: 9, source_id: "kb", chunk_id: "real", score: 0, heading: "", snippet: "",
      image_refs: [{ image_url, match_kind: "exact" }],
    }]);
    expect(saved).toContain("Answer cited 1 image");
    expect(saved).toContain("[9]Identical pixels");
  });

  it("accounts for the same resource separately across inputs and hides raw errors", async () => {
    const image_url = "/api/v1/sources/kb/assets/doc.assets/images/fig.png?publication=pub";
    const text = await render({
      kind: "tool", step: 1, name: "search_context",
      details: {
        image_inputs: [
          { input_index: 1, count: 1, error: null, routes: { image_only: { count: 2 } } },
          { input_index: 2, count: 1, error: null },
          { input_index: 3, count: 0, error: "internal_error_token" },
        ],
        image_matches: [
          { input_index: 1, rank: 1, image_url, match_kind: "similar", context_status: "incomplete" },
          { input_index: 2, rank: 1, image_url, match_kind: "partial_match", context_status: "chunk" },
        ],
      },
    }, "zh-CN", true, [{
      n: 6, source_id: "kb", chunk_id: "real", score: 0, heading: "", snippet: "",
      image_refs: [{ image_url, input_index: 2, match_kind: "partial_match" }],
    }]);
    expect(text).toContain("第 1 张图纯图召回 2 张筛选后 1 张候选图回答引用 0 张相似图片 · 原文查找未完成");
    expect(text).toContain("第 2 张图筛选后 1 张候选图回答引用 1 张[6]局部匹配");
    expect(text).toContain("第 3 张图筛选后 0 张候选图回答引用 0 张图片检索未完成");
    expect(text).not.toContain("internal_error_token");
    expect(text).not.toContain("[1]");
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
