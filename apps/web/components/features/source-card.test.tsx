import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it, vi } from "vitest";

import messages from "@/messages/zh-CN.json";
import type { Source } from "@/lib/types";
import { OctxExportProvider } from "@/components/features/octx-export-provider";
import { TooltipProvider } from "@/components/ui/tooltip";
import { SourceCard } from "./source-card";

const capabilities = vi.hoisted(() => ({ llm_model: "chat-only", extraction_model: "current-extractor" as string | undefined }));
vi.mock("@/components/features/app-shell", async (importOriginal) => ({
  ...await importOriginal<typeof import("@/components/features/app-shell")>(),
  useApp: () => ({ capabilities, timezone: "Asia/Shanghai" }),
}));

const source: Source = {
  id: "3fe9533639544615bc732d8d7a8f648e",
  name: "AI",
  description: "测试信源",
  source_type: "document",
  connector_kind: "file_upload",
  status: "active",
  document_count: 2,
  chunk_count: 2,
  event_count: 4,
  extraction_models: ["extract-a", "extract-b"],
  embedding_models: [{ model: "embed-b", dimensions: 2048 }],
  created_at: "2026-07-27T12:00:00Z",
  updated_at: "2026-07-27T12:00:00Z",
};

function renderCard() {
  return renderToStaticMarkup(
    <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
      <TooltipProvider>
        <OctxExportProvider>
          <SourceCard source={source} />
        </OctxExportProvider>
      </TooltipProvider>
    </NextIntlClientProvider>,
  );
}

describe("source card", () => {
  it("labels the current extractor independently of the chat model and historical documents", () => {
    const html = renderCard();
    expect(html).toContain(">抽取模型：current-extractor</div>");
    expect(html).not.toContain("chat-only");
    expect(html).not.toContain("extract-a");
    expect(html).not.toContain("extract-b");
    expect(html).toContain(">向量模型：embed-b (2048维)</div>");
  });

  it("uses published extraction metadata rather than the chat model with an older API", () => {
    const current = capabilities.extraction_model;
    capabilities.extraction_model = undefined;
    try {
      const html = renderCard();
      expect(html).toContain(">抽取模型：extract-a、extract-b</div>");
      expect(html).not.toContain("chat-only");
    } finally {
      capabilities.extraction_model = current;
    }
  });

  it("exposes an always-visible source id control outside its navigation link", () => {
    const html = renderCard();
    const navigationEnd = html.indexOf("</a>");
    const copyButton = html.indexOf('aria-label="复制信源 ID"');

    expect(html).toContain("信源 ID");
    expect(html).toContain(
      'title="3fe9533639544615bc732d8d7a8f648e"',
    );
    expect(navigationEnd).toBeGreaterThanOrEqual(0);
    expect(copyButton).toBeGreaterThan(navigationEnd);
  });

  it("adds a checked bulk-selection control without replacing source actions", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <TooltipProvider>
          <OctxExportProvider>
            <SourceCard source={source} selected onSelectedChange={() => {}} />
          </OctxExportProvider>
        </TooltipProvider>
      </NextIntlClientProvider>,
    );

    expect(html).toContain('aria-label="选择信源 AI"');
    expect(html).toContain('aria-checked="true"');
    expect(html).toContain('aria-label="修改信源"');
    expect(html).not.toContain('aria-label="导出为 .octx"');
  });
});
