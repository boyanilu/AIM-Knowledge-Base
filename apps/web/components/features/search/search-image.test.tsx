/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ImageHit, SearchResponse } from "@/lib/types";
import messages from "@/messages/zh-CN.json";
import { ResultList, SearchImageStatus, SearchImageStrip } from "./search-panel-sections";

const open = vi.fn();
vi.mock("@/components/features/detail-panel", () => ({ useDetailPanel: () => ({ open }) }));

const hit: ImageHit = {
  id: "i", source_id: "s", source_name: "来源", document_id: "d", chunk_id: "chunk-b",
  image_url: "/api/v1/sources/s/assets/book.assets/images/b.jpg?publication=p",
  heading: "章节", caption: "图 B", score: 0.91, match_kind: "similar", context_status: "chunk",
};
const empty: SearchResponse = {
  query: "", sections: [], events: [], entities: [], relations: [], source_hits: [],
  summary: "", exploration_id: null, stats: {},
};
const fetchImage = vi.fn(async () => ({ ok: true, blob: async () => new Blob() }));
const revoke = vi.fn();
let container: HTMLElement;
let root: Root;

beforeEach(() => {
  vi.clearAllMocks();
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("fetch", fetchImage);
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = () => "blob:preview";
    static revokeObjectURL = revoke;
  });
  container = document.createElement("div");
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  vi.unstubAllGlobals();
});

async function render(images: ImageHit[], error?: string, onImageClick?: typeof open) {
  const result = { ...empty, images, stats: { image_error: error } };
  await act(async () => root.render(
    <NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="UTC">
      <SearchImageStatus error={error} />
      <SearchImageStrip images={images} compact={false} onImageClick={onImageClick} />
      <ResultList result={result} compact={false} sort="relevance" />
    </NextIntlClientProvider>,
  ));
}

function click(text: string) {
  const button = Array.from(container.querySelectorAll("button")).find((item) => item.textContent === text);
  expect(button).toBeDefined();
  act(() => button!.click());
}

it("shows a similar image alone, opens its verified publication and releases its preview", async () => {
  await render([hit]);
  expect(container.textContent).toContain(messages.ImageMatch.similar);
  expect(container.textContent).not.toContain(messages.Search.noEvidence);
  expect(container.querySelector("img")?.src).toBe("blob:preview");
  click(messages.Search.viewOriginal);
  expect(open).toHaveBeenCalledWith({
    kind: "chunk", sourceId: "s", chunkId: "chunk-b", imageUrl: hit.image_url,
    heading: "章节", sourceName: "来源",
  });
  await render([], "generation_changed");
  expect(container.querySelector("img")).toBeNull();
  expect(revoke).toHaveBeenCalledWith("blob:preview");
  expect(container.textContent).toContain(messages.Search.imageSourceChanged);
  expect(container.textContent).not.toContain(messages.Search.noEvidence);
});

it("discards a late image download after the publication is withdrawn", async () => {
  const pending = Promise.withResolvers<Awaited<ReturnType<typeof fetchImage>>>();
  fetchImage.mockReturnValueOnce(pending.promise);
  await render([hit]);
  expect(container.querySelector(".skeleton")).not.toBeNull();
  await render([], "publication_changed");
  await act(async () => pending.resolve({ ok: true, blob: async () => new Blob() }));
  expect(container.querySelector("img")).toBeNull();
  expect(container.textContent).toContain(messages.Search.imageSourceChanged);
  expect(revoke).not.toHaveBeenCalled();
});

it("keeps the document action for ambiguous and old hits without guessing a block", async () => {
  const custom = vi.fn();
  await render([hit], undefined, custom);
  click(messages.Search.viewOriginal);
  expect(custom).toHaveBeenCalledWith(expect.objectContaining({ kind: "chunk", imageUrl: hit.image_url }));
  await render([{ ...hit, context_status: "ambiguous", match_kind: "unknown" }], undefined, custom);
  expect(container.textContent).toContain(messages.ImageMatch.unverified);
  click(messages.Search.openDocument);
  expect(custom).toHaveBeenCalledWith({ kind: "document", sourceId: "s", documentId: "d", title: "图 B" });
  expect(open).not.toHaveBeenCalled();
  await render([{ ...hit, context_status: undefined, match_kind: undefined, chunk_id: null }]);
  expect(container.textContent).not.toContain(messages.ImageMatch.unverified);
  click(messages.Search.openDocument);
  expect(open).toHaveBeenCalledWith(expect.objectContaining({ kind: "document" }));
});

it("never downloads an external URL or a resource belonging to a different source", async () => {
  await render([
    { ...hit, image_url: "https://external.example/picture.png" },
    { ...hit, source_id: "other" },
  ]);
  expect(fetchImage).not.toHaveBeenCalled();
  expect(container.textContent).toContain(messages.Search.imageUnavailable);
  expect(container.textContent).not.toContain(messages.Search.viewOriginal);
});

it("explains image failures separately from a genuine empty search", async () => {
  fetchImage.mockResolvedValueOnce({ ok: false, blob: async () => new Blob() });
  await render([hit]);
  expect(container.textContent).toContain(messages.Search.imageUnavailable);
  await render([], "index_unavailable");
  expect(container.textContent).toContain(messages.Search.imageSearchUnavailable);
  expect(container.textContent).not.toContain(messages.Search.noEvidence);
  await render([], "no_publications");
  expect(container.textContent).toContain(messages.Search.imageNoPublications);
  await render([hit], "index_incomplete");
  expect(container.textContent).toContain(messages.Search.imageIndexIncomplete);
  expect(container.textContent).toContain(messages.Search.viewOriginal);
  expect(container.textContent).not.toContain(messages.Search.imageSearchUnavailable);
  await render([]);
  expect(container.textContent).toContain(messages.Search.noEvidence);
});
