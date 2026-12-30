/** @vitest-environment jsdom */
import { act, useState } from "react";
import { createRoot } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import type { ConversationTransport } from "@/lib/conversation-runtime";
import type { Message } from "@/lib/types";
import messages from "@/messages/en-US.json";
import { ConversationPanel } from "./conversation-panel";
import { ConversationProvider, useConversationComposer, useConversationRuntime } from "./conversation-provider";

const mocks = vi.hoisted(() => ({
  limit: 16, upload: vi.fn(async () => ({ id: "new-image" })),
  exists: vi.fn(async () => true),
}));
vi.mock("@/components/features/app-shell", () => ({
  useApp: () => ({ capabilities: { llm_configured: true, search_source_candidate_limit: mocks.limit }, timezone: "UTC" }),
}));
vi.mock("@/lib/api", () => ({
  api: {
    listSources: async () => [{ id: "next", name: "Next", status: "active" }],
    uploadAttachment: mocks.upload, attachmentExists: mocks.exists,
  },
}));
vi.mock("@/components/features/auth-image", () => ({ AuthImage: () => null }));
vi.mock("@/components/features/detail-panel", () => ({ useDetailPanel: () => ({ open: vi.fn() }) }));
vi.mock("@/components/features/markdown-content", () => ({
  MarkdownContent: ({ content }: { content: string }) => <div>{content}</div>,
}));
vi.mock("./prompt-preview", () => ({ PromptPreview: () => null }));
vi.mock("./agent-activity-timeline", () => ({ AgentActivityTimeline: () => null }));

const stream = vi.fn<ConversationTransport["stream"]>();
const revoke = vi.fn();
const originalScroll = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
const image = { file: new File(["PNG"], "draft.png", { type: "image/png" }), url: "blob:draft" };
let host: HTMLDivElement;
let root: ReturnType<typeof createRoot>;
let composer!: ReturnType<typeof useConversationComposer>;
let otherComposer!: ReturnType<typeof useConversationComposer>;
const submit = () => act(async () => host.querySelector<HTMLButtonElement>('button[title="Send"]')!.click());

function Panel() {
  const runtime = useConversationRuntime();
  const [id] = useState(() => runtime.forThread("thread"));
  composer = useConversationComposer(id);
  otherComposer = useConversationComposer("other-session");
  return <ConversationPanel sessionId={id} avatarNode={null} heroNode={null} emptyTitle="Chat" emptyHint="Ask" />;
}

async function mount(scope: Message["source_scope"] = null) {
  const question: Message = {
    id: "original", thread_id: "thread", role: "user", content: "Previous question", source_scope: scope,
    citations: [], attachments: [], created_at: "2026-09-10T00:00:00Z",
  };
  const transport: ConversationTransport = {
    createThread: vi.fn(), stream, cancelRun: vi.fn(), approveTool: vi.fn(), rejectTool: vi.fn(),
    listMessages: async () => ({
      items: [question, { ...question, id: "reply", role: "assistant", content: "Answer", reply_to_id: "original" }],
      has_more: false, next_cursor: null,
    }),
  };
  await act(async () => root.render(
    <NextIntlClientProvider locale="en-US" timeZone="UTC" messages={messages}>
      <ConversationProvider agentId="agent" transport={transport}><Panel /></ConversationProvider>
    </NextIntlClientProvider>,
  ));
  await act(async () => {
    composer.setInput("Unsent draft");
    composer.setImages([image]);
    composer.setScoped([{ id: "current", name: "Current" }]);
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  mocks.limit = 16;
  stream.mockResolvedValue({ status: "completed", runId: "run" });
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("ResizeObserver", class { observe() {} unobserve() {} disconnect() {} });
  vi.stubGlobal("URL", class extends URL { static revokeObjectURL = revoke; });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: vi.fn() });
  host = document.createElement("div");
  document.body.append(host);
  root = createRoot(host);
});
afterEach(async () => {
  await act(async () => root.unmount());
  host.remove();
  if (originalScroll) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", originalScroll);
  else delete (HTMLElement.prototype as Partial<HTMLElement>).scrollIntoView;
  vi.unstubAllGlobals();
});

it.each([
  { label: "explicit", saved: [{ id: "old", name: "Old" }], expected: ["old"] },
  { label: "default", saved: [], expected: undefined },
  { label: "legacy", saved: null, expected: ["current"] },
])("retries a $label text question independently of the pending image and input", async ({ saved, expected }) => {
  await mount(saved);
  await act(async () => host.querySelector<HTMLButtonElement>('button[aria-label="Generate answer again"]')!.click());
  expect(stream.mock.calls[0][0]).toMatchObject({ query: "Previous question", sourceIds: expected, attachmentIds: undefined });
  expect(mocks.upload).not.toHaveBeenCalled();
  expect(composer.input).toBe("Unsent draft");
  expect(composer.images).toEqual([image]);
  expect(revoke).not.toHaveBeenCalled();
});

it("reuses a rejected draft upload and releases its image only after the next submission succeeds", async () => {
  await mount();
  stream.mockRejectedValueOnce(new Error("422"));
  await submit();
  expect(mocks.exists).not.toHaveBeenCalled();
  expect(composer.input).toBe("Unsent draft");
  expect(composer.images).toEqual([image]);
  expect(revoke).not.toHaveBeenCalled();
  await submit();
  expect(mocks.exists).toHaveBeenCalledExactlyOnceWith("new-image");
  expect(mocks.upload).toHaveBeenCalledTimes(1);
  expect(stream.mock.calls[1][0]).toMatchObject({ query: "Unsent draft", attachmentIds: ["new-image"] });
  expect(composer.input).toBe("");
  expect(composer.images).toEqual([]);
  expect(revoke).toHaveBeenCalledWith("blob:draft");
});

it("keeps a rejected image through a transient check failure and reuploads only a missing file", async () => {
  await mount();
  stream.mockRejectedValueOnce(new Error("422"));
  await submit();
  mocks.exists.mockRejectedValueOnce(new Error("503")).mockResolvedValueOnce(false);
  await submit();
  expect(mocks.upload).toHaveBeenCalledTimes(1);
  expect(stream).toHaveBeenCalledTimes(1);
  expect(composer.input).toBe("Unsent draft");
  expect(composer.images).toEqual([image]);
  expect(revoke).not.toHaveBeenCalled();
  mocks.upload.mockResolvedValueOnce({ id: "replacement" });
  await submit();
  expect(mocks.exists.mock.calls).toEqual([["new-image"], ["new-image"]]);
  expect(mocks.upload).toHaveBeenCalledTimes(2);
  expect(stream.mock.calls[1][0].attachmentIds).toEqual(["replacement"]);
  expect(composer.images).toEqual([]);
});

it("retains successful items from a partial upload and preserves the original image order", async () => {
  await mount();
  const other = { file: new File(["other"], "other.png", { type: "image/png" }), url: "blob:other" };
  await act(async () => composer.setImages([image, other]));
  mocks.upload.mockResolvedValueOnce({ id: "first" }).mockRejectedValueOnce(new Error("upload interrupted"))
    .mockResolvedValueOnce({ id: "second" });
  await submit();
  expect(stream).not.toHaveBeenCalled();
  expect(composer.images).toEqual([image, other]);
  await submit();
  expect(mocks.exists).toHaveBeenCalledExactlyOnceWith("first");
  expect(mocks.upload.mock.calls).toEqual([[image.file], [other.file], [other.file]]);
  expect(stream.mock.calls[0][0].attachmentIds).toEqual(["first", "second"]);
});

it("starts a new upload when the same File is added again as a new draft image", async () => {
  await mount();
  stream.mockRejectedValueOnce(new Error("422"));
  await submit();
  await act(async () => composer.setImages([{ ...image, url: "blob:replaced" }]));
  mocks.upload.mockResolvedValueOnce({ id: "different" });
  await submit();
  expect(mocks.exists).not.toHaveBeenCalled();
  expect(mocks.upload).toHaveBeenCalledTimes(2);
  expect(stream.mock.calls[1][0].attachmentIds).toEqual(["different"]);
});

it("shares a pending upload only within the same conversation", async () => {
  await mount();
  mocks.upload.mockResolvedValueOnce({ id: "first" }).mockResolvedValueOnce({ id: "other" });
  const first = composer.uploadImage(image);
  expect(composer.uploadImage(image)).toBe(first);
  await expect(first).resolves.toBe("first");
  await expect(otherComposer.uploadImage(image)).resolves.toBe("other");
  expect(mocks.exists).not.toHaveBeenCalled();
  expect(mocks.upload).toHaveBeenCalledTimes(2);
});

it("does not clear later edits when a previous draft is acknowledged", async () => {
  await mount();
  let accept!: () => void;
  stream.mockImplementationOnce(() => new Promise((resolve) => {
    accept = () => resolve({ status: "completed", runId: "run" });
  }));
  await act(async () => host.querySelector<HTMLButtonElement>('button[title="Send"]')!.click());
  const nextImage = { ...image, url: "blob:next" };
  await act(async () => {
    composer.setInput("Later question");
    composer.setImages([image, nextImage]);
    accept();
  });
  expect(composer.input).toBe("Later question");
  expect(composer.images).toEqual([nextImage]);
  expect(revoke).toHaveBeenCalledExactlyOnceWith("blob:draft");
});

it.each([16, 2])("enforces the effective source limit with a backend allowance of %i", async (limit) => {
  mocks.limit = limit;
  await mount();
  const count = Math.min(limit, 8);
  const scope = Array.from({ length: count }, (_, index) => ({ id: String(index), name: "Source " + index }));
  await act(async () => composer.setScoped(scope));
  const input = host.querySelector("textarea")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, "value")!.set!.call(input, "Unsent draft@");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  expect(host.querySelector<HTMLButtonElement>("[data-idx]")?.disabled).toBe(true);
  await act(async () => { input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true })); });
  expect(composer.scoped).toEqual(scope);
  await act(async () => composer.setScoped([...scope, { id: "extra", name: "Extra" }]));
  await act(async () => host.querySelector<HTMLButtonElement>('button[title="Send"]')!.click());
  expect(mocks.upload).not.toHaveBeenCalled();
  expect(stream).not.toHaveBeenCalled();
});
