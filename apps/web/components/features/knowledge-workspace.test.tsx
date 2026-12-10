import * as React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { NextIntlClientProvider } from "next-intl";
import { describe, expect, it } from "vitest";

import messages from "@/messages/zh-CN.json";
import type { Source } from "@/lib/types";
import {
  KnowledgeBundleExportButtons,
  KnowledgeSourceSelectionBar,
  loadKnowledgeWorkspace,
  setAllKnowledgeSourcesSelected,
  setKnowledgeSourceSelected,
  SourceRow,
  sourcesNeedingHiddenChange,
  updateSourcesHidden,
} from "./knowledge-workspace";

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
  created_at: "2026-07-27T12:00:00Z",
  updated_at: "2026-07-27T12:00:00Z",
};

describe("knowledge source row", () => {
  it("refreshes server statistics whenever the normal source list is entered", async () => {
    const calls: string[] = [];

    await loadKnowledgeWorkspace("normal", {
      ensureLoaded: async () => { calls.push("ensure"); },
      refresh: async () => { calls.push("refresh"); },
    });

    expect(calls).toEqual(["refresh"]);
  });

  it("keeps the compact workspace lazy until it is explicitly refreshed", async () => {
    const calls: string[] = [];

    await loadKnowledgeWorkspace("compact", {
      ensureLoaded: async () => { calls.push("ensure"); },
      refresh: async () => { calls.push("refresh"); },
    });

    expect(calls).toEqual(["ensure"]);
  });

  it("exposes a source id copy control outside its navigation link", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider
        locale="zh-CN"
        timeZone="Asia/Shanghai"
        messages={messages}
      >
        <SourceRow source={source} first />
      </NextIntlClientProvider>,
    );

    const navigationEnd = html.indexOf("</a>");
    const copyButton = html.indexOf('aria-label="复制信源 ID"');

    expect(html).toContain("信源 ID");
    expect(html).toContain(
      'title="3fe9533639544615bc732d8d7a8f648e"',
    );
    expect(navigationEnd).toBeGreaterThanOrEqual(0);
    expect(copyButton).toBeGreaterThan(navigationEnd);
  });

  it("adds an independently labelled selection checkbox to list rows", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <SourceRow source={source} first selected onSelectedChange={() => {}} />
      </NextIntlClientProvider>,
    );

    expect(html).toContain('role="checkbox"');
    expect(html).toContain('aria-label="选择信源 AI"');
    expect(html).toContain('aria-checked="true"');
  });

  it("selects and clears the complete source collection immutably", () => {
    const initial = new Set([source.id]);
    const toggled = setKnowledgeSourceSelected(initial, "source-2", true);
    expect([...toggled]).toEqual([source.id, "source-2"]);
    expect(initial).toEqual(new Set([source.id]));
    expect([...setKnowledgeSourceSelected(toggled, source.id, false)]).toEqual(["source-2"]);
    expect([...setAllKnowledgeSourcesSelected([source], true)]).toEqual([source.id]);
    expect(setAllKnowledgeSourcesSelected([source], false).size).toBe(0);
  });

  it("only updates selected sources whose hidden state would change", () => {
    const visible = { ...source, id: "visible", hidden: false };
    const hidden = { ...source, id: "hidden", hidden: true };
    const unset = { ...source, id: "unset", hidden: undefined };

    expect(sourcesNeedingHiddenChange([visible, hidden, unset], true).map((item) => item.id))
      .toEqual(["visible", "unset"]);
    expect(sourcesNeedingHiddenChange([visible, hidden, unset], false).map((item) => item.id))
      .toEqual(["hidden"]);
  });

  it("applies every batch update and reports a partial failure instead of aborting", async () => {
    const calls: string[] = [];
    const outcome = await updateSourcesHidden(
      [
        { ...source, id: "first", hidden: false },
        { ...source, id: "second", hidden: false },
        { ...source, id: "already-hidden", hidden: true },
      ],
      true,
      async (id) => {
        calls.push(id);
        if (id === "second") throw new Error("rejected by API");
        return {};
      },
    );

    expect(calls).toEqual(["first", "second"]);
    expect(outcome.attempted).toBe(2);
    expect(outcome.failed).toBe(1);
    expect(outcome.firstError).toBeInstanceOf(Error);
  });

  it("shows selected counts and switches between select-all and clear-all", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <KnowledgeSourceSelectionBar
          sourceCount={1}
          selectedCount={1}
          onSelectAll={() => {}}
        />
      </NextIntlClientProvider>,
    );

    expect(html).toContain("取消全选");
    expect(html).toContain("已选 1 项");
    expect(html).toContain('aria-checked="true"');
  });

  it("offers batch and all-source export actions with the selected count", () => {
    const html = renderToStaticMarkup(
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <KnowledgeBundleExportButtons
          selectedCount={2}
          disabled={false}
          onBatchExport={() => {}}
          onExportAll={() => {}}
        />
      </NextIntlClientProvider>,
    );

    expect(html).toContain("批量导出（2 项）");
    expect(html).toContain("导出全部信源");
    expect(html).not.toContain(">sag<");
  });
});
