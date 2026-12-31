import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentStreamProtocolError, type AgentEvent, type AgentEventType, type AgentRunOutcome } from "./sse";
import type { Message, MessagePage, UniverseActivation } from "./types";
import {
  ConversationBusyError,
  ConversationRuntime,
  type ConversationTransport,
} from "./conversation-runtime";

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason: unknown) => void;
}

function deferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason: unknown) => void;
  const promise = new Promise<T>((ok, fail) => {
    resolve = ok;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function message(id: string, content: string, promptPreview?: string): Message {
  return {
    id,
    thread_id: "thread-1",
    role: "assistant",
    content,
    citations: [],
    attachments: [],
    steps: [],
    prompt_preview: promptPreview,
    created_at: "2026-07-12T00:00:00Z",
  };
}

function persistedMessage(overrides: {
  id: string;
  role: Message["role"];
  content: string;
  created_at: string;
  status?: Message["status"];
  error?: Message["error"];
}): Message {
  return {
    id: overrides.id,
    thread_id: "thread-1",
    role: overrides.role,
    content: overrides.content,
    citations: [],
    attachments: [],
    steps: [],
    status: overrides.status,
    error: overrides.error,
    created_at: overrides.created_at,
  };
}

function messageRange(from: number, to: number): Message[] {
  return Array.from({ length: to - from + 1 }, (_, index) => {
    const value = from + index;
    return message(`message-${value}`, `消息 ${value}`);
  });
}

function persistedAnswer(): MessagePage {
  return page([
    {
      id: "server-user",
      thread_id: "thread-1",
      run_id: "run-1",
      role: "user",
      content: "现在几点",
      citations: [],
      attachments: [],
      steps: [],
      created_at: "2026-07-12T00:00:00Z",
    },
    {
      id: "server-assistant",
      run_id: "run-1",
      reply_to_id: "server-user",
      thread_id: "thread-1",
      role: "assistant",
      content: "现在是八点",
      citations: [],
      attachments: [],
      steps: [{ kind: "answer", step: 1, ms: 200 }],
      created_at: "2026-07-12T00:00:01Z",
    },
  ]);
}

function page(items: Message[] = []): MessagePage {
  return { items, has_more: false, next_cursor: null };
}

function event(
  type: AgentEventType,
  sequence: number,
  payload: Record<string, unknown> = {},
  turn = 1,
  runId = "run-1",
): AgentEvent {
  return {
    version: 1,
    type,
    run_id: runId,
    sequence,
    timestamp: "2026-07-12T00:00:00Z",
    turn,
    payload,
  };
}

class FakeTransport implements ConversationTransport {
  readonly streamResult = deferred<AgentRunOutcome>();
  readonly createCalls: string[] = [];
  readonly cancelCalls: string[] = [];
  readonly approvalCalls: string[] = [];
  readonly deleteCalls: string[] = [];
  readonly historyPages: MessagePage[] = [];
  readonly historyCursors: Array<string | null | undefined> = [];
  readonly streamCalls: Array<{ webEnabled: boolean; knowledgeOnly?: boolean; sourceIds?: string[] }> = [];
  approvalResult: Promise<void> | null = null;
  onEvent: ((event: AgentEvent) => void) | null = null;
  streamSignal: AbortSignal | null = null;
  createdThreadId = "thread-created";

  async createThread(input: { title: string }): Promise<{ id: string }> {
    this.createCalls.push(input.title);
    return { id: this.createdThreadId };
  }

  async listMessages(input?: { cursor?: string | null }): Promise<MessagePage> {
    this.historyCursors.push(input?.cursor);
    return this.historyPages.shift() ?? page();
  }

  stream(input: Parameters<ConversationTransport["stream"]>[0]): Promise<AgentRunOutcome> {
    this.streamCalls.push({
      webEnabled: input.webEnabled,
      knowledgeOnly: input.knowledgeOnly,
      sourceIds: input.sourceIds,
    });
    this.onEvent = input.onEvent;
    this.streamSignal = input.signal;
    return this.streamResult.promise;
  }

  async cancelRun(input: { runId: string }): Promise<void> {
    this.cancelCalls.push(input.runId);
  }

  async approveTool(input: { toolCallId: string }): Promise<void> {
    this.approvalCalls.push(`approve:${input.toolCallId}`);
    if (this.approvalResult) await this.approvalResult;
  }

  async rejectTool(input: { toolCallId: string }): Promise<void> {
    this.approvalCalls.push(`reject:${input.toolCallId}`);
  }

  async deleteMessage(input: { messageId: string }): Promise<void> {
    this.deleteCalls.push(input.messageId);
  }

  emit(value: AgentEvent): void {
    if (!this.onEvent) throw new Error("stream has not started");
    this.onEvent(value);
  }
}

/**
 * FakeTransport 只能处理单次 stream。这里扩展一个允许排队多轮 stream 的版本,
 * 保留 FakeTransport 的其它行为(历史分页、审批、取消、删除)。
 */
class SequentialTransport extends FakeTransport {
  readonly streamQueue: Array<Deferred<AgentRunOutcome>> = [];

  enqueueStream(): Deferred<AgentRunOutcome> {
    const next = deferred<AgentRunOutcome>();
    this.streamQueue.push(next);
    return next;
  }

  stream(input: Parameters<ConversationTransport["stream"]>[0]): Promise<AgentRunOutcome> {
    this.streamCalls.push({
      webEnabled: input.webEnabled,
      knowledgeOnly: input.knowledgeOnly,
      sourceIds: input.sourceIds,
    });
    this.onEvent = input.onEvent;
    this.streamSignal = input.signal;
    const pending = this.streamQueue.shift();
    if (!pending) throw new Error("stream called without enqueued outcome");
    return pending.promise;
  }
}

function runtime(
  transport: ConversationTransport,
  options: {
    onUniverseActivation?: (activation: UniverseActivation) => void;
    maxSessions?: number;
    maxMessagesPerSession?: number;
  } = {},
) {
  let serial = 0;
  return new ConversationRuntime({
    agentId: "agent-1",
    transport,
    flushIntervalMs: 50,
    stopGraceMs: 100,
    now: () => 1_000,
    createId: (prefix) => `${prefix}-${++serial}`,
    ...options,
  });
}

afterEach(() => {
  vi.useRealTimers();
});

describe("conversation runtime", () => {
  it.each([false, true])("retries the linked question even when turns interleave (paged=%s)", async (paged) => {
    const transport = new FakeTransport();
    const stream = vi.spyOn(transport, "stream");
    const original: Message = {
      ...message("one", "question one"), role: "user", source_scope: [{ id: "A", name: "A" }],
    };
    const recent: Message[] = [
      { ...message("two", "question two"), role: "user", source_scope: [{ id: "B", name: "B" }] },
      { ...message("answer", "answer one"), reply_to_id: original.id },
    ];
    if (paged) {
      transport.historyPages.push(
        { items: recent, has_more: true, next_cursor: "older" },
        { items: [message("other", "earlier")], has_more: true, next_cursor: "oldest" },
        page([original]),
      );
    } else {
      transport.historyPages.push(page([original, ...recent]));
    }
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    await conversations.ensureHistory(id);
    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await conversations.retry(id, "answer", { fallbackScope: [{ id: "C", name: "C" }] });
    expect(stream.mock.calls[0][0]).toMatchObject({
      query: original.content, sourceIds: ["A"], attachmentIds: undefined, historyMessageId: undefined,
    });
    expect(transport.historyCursors).toEqual(paged ? [null, "older", "oldest"] : [null]);
  });

  it("restarts retry pagination when an unsaved turn pushes the linked question out of view", async () => {
    const transport = new FakeTransport();
    const original: Message = {
      ...message("one", "question one"), role: "user", source_scope: [{ id: "A", name: "A" }],
    };
    const recent: MessagePage = {
      items: [
        original,
        { ...message("two", "question two"), role: "user" },
        { ...message("answer", "answer one"), reply_to_id: original.id },
        ...messageRange(1, 37),
      ],
      has_more: true,
      next_cursor: "before-one",
    };
    transport.historyPages.push(recent, recent);
    const stream = vi.spyOn(transport, "stream")
      .mockResolvedValueOnce({ status: "failed", runId: "rejected" })
      .mockResolvedValueOnce({ status: "completed", runId: "retry" });
    const conversations = runtime(transport, { maxMessagesPerSession: 41 });
    const id = conversations.forThread("thread-1");
    await conversations.ensureHistory(id);
    await conversations.send(id, { query: "unsaved" });
    const snapshot = conversations.getSessionSnapshot(id);
    expect(snapshot.messages[0].id).toBe("two");
    expect(snapshot.history).toMatchObject({ hasMore: false, nextCursor: null });
    await conversations.retry(id, "answer", { fallbackScope: [{ id: "C", name: "C" }] });
    expect(transport.historyCursors).toEqual([null, null]);
    expect(stream.mock.calls[1][0]).toMatchObject({ query: original.content, sourceIds: ["A"] });
  });

  it("does not substitute an unrelated user when a linked question is missing", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(page([
      { ...message("two", "question two"), role: "user" },
      { ...message("answer", "answer one"), reply_to_id: "one" },
    ]));
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    await conversations.ensureHistory(id);
    await expect(conversations.retry(id, "answer")).rejects.toThrow();
    expect(transport.streamCalls).toEqual([]);
  });

  it.each([
    { label: "legacy", scope: null, expected: ["current"] },
    { label: "default", scope: [], expected: undefined },
    { label: "explicit", scope: [{ id: "saved", name: "Saved" }], expected: ["saved"] },
  ])("retries an image question with its $label source scope", async ({ scope, expected }) => {
    const transport = new FakeTransport();
    const stream = vi.spyOn(transport, "stream");
    transport.historyPages.push(page([
      { ...message("one", ""), role: "user", source_scope: scope, attachments: [{ id: "image" }] },
      { ...message("answer", "answer one"), reply_to_id: "one" },
    ]));
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    await conversations.ensureHistory(id);
    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await conversations.retry(id, "answer", { fallbackScope: [{ id: "current", name: "Current" }] });
    expect(stream.mock.calls[0][0]).toMatchObject({
      sourceIds: expected, historyMessageId: "one", attachmentIds: ["image"],
    });
  });

  it("acknowledges a draft only once after acceptance, never on a rejected request", async () => {
    const transport = new SequentialTransport();
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    const onAccepted = vi.fn();
    const request = { query: "draft", attachmentIds: ["img"], onAccepted };
    const rejected = transport.enqueueStream();
    const first = conversations.send(id, request);
    rejected.reject(new Error("422"));
    await expect(first).rejects.toThrow("422");
    expect(onAccepted).not.toHaveBeenCalled();
    expect(conversations.getSessionSnapshot(id).messages.at(-1)?.persisted).toBe(false);
    const accepted = transport.enqueueStream();
    const second = conversations.send(id, request);
    transport.emit(event("run.started", 1, { user_message_id: "saved" }));
    expect(onAccepted).toHaveBeenCalledOnce();
    accepted.resolve({ status: "completed", runId: "run-1" });
    await second;
    expect(onAccepted).toHaveBeenCalledOnce();
  });

  it.each(["ok", "failed", "cancelled"] as const)("deletes only a persisted %s answer and keeps it if deletion fails", async (status) => {
    const transport = new FakeTransport();
    const items = [
      { ...message("question", "question"), role: "user" as const },
      { ...message("answer", ""), status, reply_to_id: "question" },
      message("sibling", "other answer"),
    ];
    transport.historyPages.push(page(items));
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    await conversations.ensureHistory(id);
    const snapshot = () => conversations.getSessionSnapshot(id).messages;
    expect(snapshot()[1].persisted).toBe(true);
    if (status !== "ok") expect(snapshot()[1].errorMessage).toBeTruthy();
    vi.spyOn(transport, "deleteMessage").mockRejectedValueOnce(new Error("503"));
    await expect(conversations.deleteMessage(id, "answer")).rejects.toThrow("503");
    expect(snapshot().map((row) => row.id)).toEqual(["question", "answer", "sibling"]);
    await conversations.deleteMessage(id, "answer");
    expect(snapshot().map((row) => row.id)).toEqual(["question", "sibling"]);
    expect(transport.deleteCalls).toEqual(["answer"]);
  });

  it("keeps incomplete output visibly failed through the live terminal event and history refresh", async () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const id = conversations.forThread("thread-1");
    const error = { code: "incomplete_response", message: "Answer incomplete" };
    const sending = conversations.send(id, { query: "test" });
    transport.emit(event("run.started", 1, { user_message_id: "one" }));
    transport.emit(event("run.failed", 2, { partial_output: "Part", error, message_id: "answer" }));
    expect(conversations.getSessionSnapshot(id).messages.at(-1)?.content).toBe("Part");
    transport.historyPages.push(page([
      { ...message("one", "test"), role: "user" },
      { ...message("answer", "Part"), reply_to_id: "one", status: "failed", error },
    ]));
    transport.streamResult.resolve({ status: "failed", error, runId: "run-1", messageId: "answer" });
    await sending;
    expect(conversations.getSessionSnapshot(id).messages.at(-1)).toMatchObject({
      content: "Part", delivery: "failed", errorMessage: error.message, persisted: true,
    });
  });

  it("snapshots selected sources before streaming and accepts authoritative server names", async () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    const scope = [{ id: "source-1", name: "Original name" }];
    const running = conversations.send(sessionId, { query: "Question", sourceScope: scope });
    scope[0].name = "Changed composer";
    expect(conversations.getSessionSnapshot(sessionId).messages[0].sourceScope).toEqual([
      { id: "source-1", name: "Original name" },
    ]);
    expect(transport.streamCalls[0].sourceIds).toEqual(["source-1"]);

    const savedScope = [{ id: "source-1", name: "Server snapshot" }];
    transport.emit(event("run.started", 0, {
      user_message_id: "server-user", source_scope: savedScope,
      sources: [{ id: "other-source", name: "Resolved defaults must not become badges" }],
    }));
    expect(conversations.getSessionSnapshot(sessionId).messages[0]).toMatchObject({
      id: "server-user", sourceScope: savedScope,
    });
    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await running;
    expect(conversations.getSessionSnapshot(sessionId).messages[0].sourceScope).toEqual(savedScope);
    conversations.dispose();
  });

  it("restores saved scopes and distinguishes default from unknown legacy history", async () => {
    const transport = new FakeTransport();
    const historical = persistedMessage({
      id: "scoped", role: "user", content: "Scoped question", created_at: "2026-07-12T00:00:00Z",
    });
    transport.historyPages.push(page([
      { ...historical, source_scope: [{ id: "deleted-source", name: "Historical name" }] },
      { ...historical, id: "default", source_scope: [] },
      { ...historical, id: "legacy" },
    ]));
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    await conversations.ensureHistory(sessionId);
    expect(conversations.getSessionSnapshot(sessionId).messages.map((item) => item.sourceScope)).toEqual([
      [{ id: "deleted-source", name: "Historical name" }], [], null,
    ]);
    conversations.dispose();
  });

  it("keeps different source selections on successive turns and default scope empty", async () => {
    const transport = new SequentialTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    for (const scope of [[{ id: "source-1", name: "First" }], [{ id: "source-2", name: "Second" }], []]) {
      const pending = transport.enqueueStream();
      const running = conversations.send(sessionId, { query: "Question", sourceScope: scope });
      pending.resolve({ status: "completed", runId: "run-1" });
      await running;
    }
    expect(conversations.getSessionSnapshot(sessionId).messages.filter((item) => item.role === "user")
      .map((item) => item.sourceScope)).toEqual([
      [{ id: "source-1", name: "First" }], [{ id: "source-2", name: "Second" }], [],
    ]);
    expect(transport.streamCalls.map((item) => item.sourceIds)).toEqual([["source-1"], ["source-2"], undefined]);
    conversations.dispose();
  });

  it("keeps stable session/thread identity and loads MessagePage history", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(
      page([message("message-1", "历史回答", "【系统指令】\n规则\n\n【当前问题】\n问题")]),
    );
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });

    expect(conversations.forThread("thread-1")).toBe(sessionId);
    expect(conversations.getIndexSnapshot().activeSessionId).toBe(sessionId);

    await conversations.ensureHistory(sessionId);
    expect(conversations.getSessionSnapshot(sessionId)).toMatchObject({
      threadId: "thread-1",
      history: { status: "ready", hasMore: false, nextCursor: null },
      messages: [
        {
          id: "message-1",
          content: "历史回答",
          delivery: "persisted",
          promptPreview: "【系统指令】\n规则\n\n【当前问题】\n问题",
        },
      ],
    });
  });

  it("preserves the image reference source during streaming, finalization and history reload", async () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    const snapshot = () => conversations.getSessionSnapshot(sessionId);
    const citation = {
      n: 1, chunk_id: "chunk", source_id: "kb", heading: "图", snippet: "原文",
      score: 0, score_source: "image_reference",
      image_refs: [{
        image_url: "/api/v1/sources/kb/assets/doc.assets/images/fig.png?publication=pub",
        match_kind: "exact",
      }],
    };
    const details = { matches: [citation] };
    const running = conversations.send(sessionId, { query: "", attachmentIds: ["image"] });
    transport.emit(event("tool.completed", 1, {
      tool_call_id: "lookup", name: "search_context", details, artifacts: { citations: [citation] },
    }));
    expect(snapshot().run?.steps[0].details).toEqual(details);
    expect(snapshot().messages.at(-1)?.citations[0]).toMatchObject(citation);
    transport.emit(event("run.completed", 2, { output: "图 [1]", citations: [citation] }));
    expect(snapshot().messages.at(-1)?.citations[0]).toMatchObject(citation);
    const saved = message("answer", "图 [1]");
    saved.citations = [citation];
    saved.steps = [{ kind: "tool", step: 1, name: "search_context", details }];
    transport.historyPages.push(page([saved]));
    transport.streamResult.resolve({ status: "completed", runId: "run-1", messageId: saved.id });
    await running;
    expect(snapshot().messages.at(-1)).toMatchObject({
      delivery: "persisted", citations: [citation], steps: [{ details }],
    });
  });

  it("normalizes persisted external citations without treating them as knowledge chunks", async () => {
    const transport = new FakeTransport();
    const persisted = message("message-1", "带外部来源的历史回答");
    persisted.citations = [
      {
        n: 1,
        kind: "external",
        url: "https://news.example.com/story",
        title: "外部报道",
        source: "Example News",
        mapped: false,
        claim_level: "run",
      } as unknown as Message["citations"][number],
    ];
    transport.historyPages.push(page([persisted]));
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });

    await conversations.ensureHistory(sessionId);

    expect(conversations.getSessionSnapshot(sessionId).messages[0].citations).toEqual([
      {
        n: 1,
        kind: "external",
        chunk_id: null,
        heading: "外部报道",
        snippet: "",
        score: 0,
        source_id: null,
        source_name: "Example News",
        url: "https://news.example.com/story",
        title: "外部报道",
        source: "Example News",
        mapped: false,
        claim_level: "run",
      },
    ]);
  });

  it("prepends older history by cursor and de-duplicates overlapping ids", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(
      {
        items: [message("message-2", "第二条"), message("message-3", "第三条")],
        has_more: true,
        next_cursor: "older-1",
      },
      {
        items: [message("message-1", "第一条"), message("message-2", "重复第二条")],
        has_more: false,
        next_cursor: null,
      },
    );
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });

    await conversations.ensureHistory(sessionId);
    await conversations.loadOlder(sessionId);

    expect(transport.historyCursors).toEqual([null, "older-1"]);
    expect(
      conversations.getSessionSnapshot(sessionId).messages.map((item) => item.id),
    ).toEqual(["message-1", "message-2", "message-3"]);
    expect(conversations.getSessionSnapshot(sessionId).history).toMatchObject({
      status: "ready",
      hasMore: false,
      nextCursor: null,
    });
  });

  it("stops older pagination at the per-session message window", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(
      {
        items: messageRange(81, 120),
        has_more: true,
        next_cursor: "older-1",
      },
      {
        items: messageRange(41, 80),
        has_more: true,
        next_cursor: "older-2",
      },
      {
        items: messageRange(1, 40),
        has_more: true,
        next_cursor: "older-3",
      },
    );
    const conversations = runtime(transport, { maxMessagesPerSession: 100 });
    const sessionId = conversations.forThread("thread-1", { activate: true });

    await conversations.ensureHistory(sessionId);
    await conversations.loadOlder(sessionId);
    await conversations.loadOlder(sessionId);

    const snapshot = conversations.getSessionSnapshot(sessionId);
    const ids = snapshot.messages.map((item) => item.id);
    expect(ids).toHaveLength(100);
    expect(ids[0]).toBe("message-21");
    expect(ids.at(-1)).toBe("message-120");
    expect(new Set(ids)).toHaveLength(100);
    expect(snapshot.history).toMatchObject({
      status: "ready",
      hasMore: false,
      nextCursor: null,
    });

    await conversations.loadOlder(sessionId);
    expect(transport.historyCursors).toEqual([null, "older-1", "older-2"]);
  });

  it("clamps small limits to one page and protects the active user/assistant pair", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(
      {
        items: messageRange(1, 40),
        has_more: true,
        next_cursor: "older-1",
      },
      {
        items: messageRange(41, 80),
        has_more: true,
        next_cursor: "older-2",
      },
    );
    const conversations = runtime(transport, { maxMessagesPerSession: 5 });
    const sessionId = conversations.forThread("thread-1", { activate: true });
    await conversations.ensureHistory(sessionId);

    const running = conversations.send(sessionId, { query: "当前问题" });
    await conversations.ensureHistory(sessionId, { force: true });

    const active = conversations.getSessionSnapshot(sessionId);
    expect(active.messages).toHaveLength(40);
    expect(active.messages.filter((item) => item.delivery === "pending")).toMatchObject([
      { role: "user", content: "当前问题" },
    ]);
    expect(active.messages.filter((item) => item.delivery === "streaming")).toMatchObject([
      { role: "assistant" },
    ]);
    expect(new Set(active.messages.map((item) => item.id))).toHaveLength(40);

    await conversations.loadOlder(sessionId);
    expect(transport.historyCursors).toEqual([null, null]);
    expect(conversations.getSessionSnapshot(sessionId).history).toMatchObject({
      hasMore: false,
      nextCursor: null,
    });

    transport.streamResult.resolve({ status: "cancelled", runId: "run-1" });
    await running;
    const finished = conversations.getSessionSnapshot(sessionId);
    expect(finished.messages).toHaveLength(40);
    expect(finished.messages.some((item) => item.role === "user" && item.content === "当前问题")).toBe(true);
    expect(finished.messages.at(-1)).toMatchObject({
      role: "assistant",
      delivery: "cancelled",
    });
  });

  it("bounds the session cache with LRU while protecting active and subscribed sessions", () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport, { maxSessions: 3 });
    const active = conversations.forThread("thread-active", { activate: true });
    const subscribed = conversations.forThread("thread-subscribed");
    const unsubscribe = conversations.subscribeSession(subscribed, () => {});
    const evictable = conversations.forThread("thread-evictable");

    conversations.forThread("thread-new");
    const sessionIds = conversations.getIndexSnapshot().sessions.map((item) => item.sessionId);
    expect(sessionIds).toHaveLength(3);
    expect(sessionIds).toContain(active);
    expect(sessionIds).toContain(subscribed);
    expect(sessionIds).not.toContain(evictable);

    unsubscribe();
  });

  it("has one global active run, batches tokens, and survives subscriber unmount", async () => {
    vi.useFakeTimers();
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const first = conversations.forThread("thread-1", { activate: true });
    const second = conversations.forThread("thread-2");
    const listener = vi.fn();
    const unsubscribe = conversations.subscribeSession(first, listener);

    const running = conversations.send(first, { query: "现在几点" });
    expect(conversations.getIndexSnapshot().activeRunSessionId).toBe(first);
    await expect(conversations.send(second, { query: "另一个问题" })).rejects.toBeInstanceOf(
      ConversationBusyError,
    );

    unsubscribe();
    transport.emit(event("run.started", 0, { user_message_id: "server-user" }));
    transport.emit(event("turn.started", 1));
    transport.emit(event("message.delta", 2, { role: "assistant", delta: "现在" }));
    transport.emit(event("message.delta", 3, { role: "assistant", delta: "是八点" }));
    expect(conversations.getSessionSnapshot(first).messages.at(-1)?.content).toBe("");

    await vi.advanceTimersByTimeAsync(49);
    expect(conversations.getSessionSnapshot(first).messages.at(-1)?.content).toBe("");
    await vi.advanceTimersByTimeAsync(1);
    expect(conversations.getSessionSnapshot(first).messages.at(-1)?.content).toBe("现在是八点");

    transport.emit(
      event("message.completed", 4, {
        message: { role: "assistant" },
        duration_ms: 200,
        has_tool_calls: false,
      }),
    );
    transport.emit(
      event("run.completed", 5, { citations: [], prompt_preview: "统一提示预览" }),
    );
    transport.historyPages.push(persistedAnswer());
    transport.streamResult.resolve({
      status: "completed",
      runId: "run-1",
      messageId: "server-assistant",
    });
    await running;

    expect(conversations.getSessionSnapshot(first).run).toBeNull();
    expect(conversations.getSessionSnapshot(first).messages.at(-1)).toMatchObject({
      runId: "run-1",
      content: "现在是八点",
      delivery: "persisted",
      steps: [{ kind: "answer", ms: 200 }],
      promptPreview: "统一提示预览",
    });
    expect(conversations.getSessionSnapshot(first).messages).toHaveLength(2);
    expect(transport.streamSignal?.aborted).toBe(false);
  });

  it("captures web access per round and always sends an explicit boolean", async () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });

    const first = conversations.send(sessionId, {
      query: "查询最新动态",
      webEnabled: true,
    });
    expect(transport.streamCalls).toEqual([{ webEnabled: true, knowledgeOnly: undefined }]);

    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await first;

    await conversations.send(sessionId, { query: "只根据知识库回答" });
    expect(transport.streamCalls).toEqual([
      { webEnabled: true, knowledgeOnly: undefined },
      { webEnabled: false, knowledgeOnly: undefined },
    ]);
  });

  it("replaces buffered stream text with the canonical terminal answer and citations", async () => {
    vi.useFakeTimers();
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });
    const running = conversations.send(sessionId, { query: "核验资料" });

    transport.emit(event("message.delta", 1, { delta: "未校验内容 [99]" }));
    transport.emit(
      event("run.completed", 2, {
        output: "已核验结论 [1]",
        citations: [
          {
            n: 1,
            chunk_id: "chunk-1",
            source_id: "source-1",
            heading: "依据",
            snippet: "原文",
            score: 0.9,
            event_refs: [
              {
                id: "event-1",
                title: "真实事件标题",
                summary: "真实事件摘要。",
                category: "产品动态",
              },
            ],
          },
        ],
        prompt_preview: "【系统指令】\n规则\n\n【当前问题】\n核验资料",
      }),
    );

    const terminal = conversations.getSessionSnapshot(sessionId).messages.at(-1);
    expect(terminal).toMatchObject({
      content: "已核验结论 [1]",
      citations: [
        {
          n: 1,
          chunk_id: "chunk-1",
          source_id: "source-1",
          event_refs: [
            {
              id: "event-1",
              title: "真实事件标题",
              summary: "真实事件摘要。",
              category: "产品动态",
            },
          ],
        },
      ],
    });
    await vi.advanceTimersByTimeAsync(100);
    expect(conversations.getSessionSnapshot(sessionId).messages.at(-1)?.content).toBe(
      "已核验结论 [1]",
    );

    transport.historyPages.push(page());
    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await running;
  });

  it.each(["completed", "failed", "cancelled"] as const)(
    "drops streamed image evidence as soon as a %s run invalidates its sources",
    async (status) => {
      vi.useFakeTimers();
      const transport = new FakeTransport();
      const conversations = runtime(transport);
      const sessionId = conversations.forThread("thread-1", { activate: true });
      const snapshot = () => conversations.getSessionSnapshot(sessionId);
      const running = conversations.send(sessionId, { query: "", attachmentIds: ["image"] });
      transport.emit(event("tool.completed", 1, {
        name: "search_context",
        tool_call_id: "lookup",
        details: { count: 1, output_preview: "旧图" },
        artifacts: { citations: [{
          n: 1, chunk_id: "chunk", source_id: "kb", heading: "图", snippet: "原文", score: 0,
        }] },
      }));
      transport.emit(event("message.delta", 2, { delta: "已显示 [1]" }));
      await vi.advanceTimersByTimeAsync(50);
      expect(snapshot().messages.at(-1)?.content).toBe("已显示 [1]");
      expect(snapshot().messages.at(-1)?.citations).toHaveLength(1);
      expect(snapshot().run?.steps.find((step) => step.kind === "tool")?.details?.output_preview).toBe("旧图");
      transport.emit(event("message.delta", 3, { delta: "缓冲的旧内容" }));
      const notice = "图片来源已变更，请重新检索。";
      transport.emit(event(`run.${status}`, 4, {
        image_sources_invalidated: true,
        ...(status === "completed" ? { output: notice } : { partial_output: notice }),
        prompt_preview: "旧提示",
        citations: [],
      }));
      expect(snapshot().run?.steps).toEqual([]);
      expect(snapshot().messages.at(-1)).toMatchObject({
        content: notice, citations: [], promptPreview: undefined,
      });
      await vi.advanceTimersByTimeAsync(100);
      expect(snapshot().messages.at(-1)?.content).toBe(notice);

      const messageId = status === "completed" ? undefined : "saved-answer";
      if (status === "failed") {
        transport.historyPages.push(page([{ ...message("saved-answer", "已保存的失效提示"), status }]));
      } else if (status === "cancelled") {
        vi.spyOn(transport, "listMessages").mockRejectedValueOnce(new Error("离线"));
      }
      transport.streamResult.resolve({ status, runId: "run-1", messageId });
      await running;
      expect(snapshot().messages.at(-1)).toMatchObject({
        content: status === "failed" ? "已保存的失效提示" : notice, citations: [], steps: [],
      });
    },
  );

  it.each(["failed", "cancelled"] as const)(
    "keeps partial text if a %s run has no persisted message ID or tool steps",
    async (status) => {
      const transport = new FakeTransport();
      const conversations = runtime(transport);
      const sessionId = conversations.forThread("thread-1");
      const running = conversations.send(sessionId, { query: "普通文字问题" });
      transport.emit(event("message.delta", 1, { delta: "部分回答" }));
      transport.emit(event(`run.${status}`, 2, { partial_output: "" }));
      transport.streamResult.resolve({ status, runId: "run-1" });
      await running;
      expect(transport.historyCursors).toEqual([]);
      expect(conversations.getSessionSnapshot(sessionId).messages.at(-1)).toMatchObject({
        content: "部分回答", delivery: status,
      });
    },
  );

  it.each(["failed", "cancelled"] as const)(
    "replaces visible and buffered previews with the %s partial and final citations",
    async (status) => {
      vi.useFakeTimers();
      const transport = new FakeTransport();
      const conversations = runtime(transport);
      const sessionId = conversations.forThread("thread-1");
      const running = conversations.send(sessionId, { query: "", attachmentIds: ["image"] });
      const original = { n: 7, chunk_id: "draft", source_id: "kb", heading: "", snippet: "", score: 0 };
      const ref = {
        image_url: "/api/v1/sources/kb/assets/book.assets/images/a.png?publication=pub",
        match_kind: "similar", input_index: 1,
      };
      const citations = status === "failed" ? [{ ...original, n: 2, chunk_id: "real", image_refs: [ref] }] : [];
      const partial_output = status === "failed" ? "原图 [2]" : "";
      transport.emit(event("run.started", 0, { citations: [original] }));
      transport.emit(event("message.delta", 1, { delta: "候选 [7]" }));
      await vi.advanceTimersByTimeAsync(50);
      transport.emit(event("message.delta", 2, { delta: "等待刷新" }));
      transport.emit(event(`run.${status}`, 3, { partial_output, citations }));
      const answer = () => conversations.getSessionSnapshot(sessionId).messages.at(-1);
      expect(answer()).toMatchObject({ content: partial_output, citations });
      await vi.advanceTimersByTimeAsync(100);
      transport.streamResult.resolve({ status, runId: "run-1" });
      await running;
      expect(answer()).toMatchObject({ content: partial_output, citations, delivery: status });
    },
  );

  it("does not join partial image links from separate assistant messages or tool output", async () => {
    vi.useFakeTimers();
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    const running = conversations.send(sessionId, { query: "核对", attachmentIds: ["image"] });
    transport.emit(event("message.delta", 1, { delta: "![图片](" }));
    await vi.advanceTimersByTimeAsync(50);
    transport.emit(event("message.delta", 2, { delta: "/api/" }));
    transport.emit(event("message.completed", 3, { message: { role: "assistant" }, has_tool_calls: true }));
    const answer = () => conversations.getSessionSnapshot(sessionId).messages.at(-1);
    expect(answer()?.content).toBe("");
    transport.emit(event("message.delta", 4, { delta: "discard this preamble" }));
    transport.emit(event("message.started", 5, { role: "assistant" }, 2));
    transport.emit(event("message.delta", 6, { role: "tool", delta: "private" }, 2));
    transport.emit(event("message.delta", 7, { role: "assistant", delta: "image.png)" }, 2));
    await vi.advanceTimersByTimeAsync(100);
    expect(answer()?.content).toBe("image.png)");
    transport.emit(event("run.completed", 8, { output: "done", citations: [] }, 2));
    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await running;
  });

  it.each(["stream error", "missing answer", "different reply", "stopped", "recovered"])(
    "discards unconfirmed image evidence and only restores a saved reply for the same question (%s)",
    async (scenario) => {
      vi.useFakeTimers();
      const transport = new FakeTransport();
      const conversations = runtime(transport);
      const sessionId = conversations.forThread("thread-1");
      const running = conversations.send(sessionId, { query: "图", attachmentIds: ["image"] });
      const state = () => conversations.getSessionSnapshot(sessionId);
      transport.emit(event("run.started", 0, { user_message_id: "server-user" }));
      transport.emit(event("tool.completed", 1, {
        name: "search_context", tool_call_id: "tool", details: { image_count: 1 },
        artifacts: { citations: [
          { n: 1, chunk_id: "chunk", source_id: "kb", heading: "", snippet: "临时", score: 0 },
        ] },
      }));
      transport.emit(event("message.delta", 2, { delta: "临时图源 [1]" }));
      await vi.advanceTimersByTimeAsync(50);
      transport.emit(event("message.delta", 3, { delta: "pending" }));
      if (scenario === "recovered" || scenario === "different reply") {
        const [question, answer] = persistedAnswer().items;
        const other = { ...message("other", "无关回答"), run_id: "other-run", reply_to_id: "other-user" };
        transport.historyPages.push(page(scenario === "recovered" ? [question, other, answer] : [question, other]));
      }
      if (scenario === "missing answer") {
        transport.historyPages.push(page([message("old", "无关回答"), persistedAnswer().items[0]]));
      }
      const history = vi.spyOn(transport, "listMessages");
      if (scenario === "stream error") {
        history.mockRejectedValueOnce(new Error("offline"));
        transport.streamResult.reject(new Error("socket failed"));
        await expect(running).resolves.toMatchObject({ outcome: { status: "failed" } });
      } else {
        if (scenario === "stopped") {
          await conversations.stop(sessionId);
          await vi.advanceTimersByTimeAsync(110);
          transport.streamResult.reject(new DOMException("Aborted", "AbortError"));
        } else {
          transport.emit(event("run.failed", 4, { output_unconfirmed: true }));
          expect(state().run?.steps).toEqual([]);
          expect(state().messages.at(-1)).toMatchObject({ content: "", citations: [] });
          transport.streamResult.resolve({ status: "failed", runId: "run-1" });
        }
        await running;
      }
      await vi.advanceTimersByTimeAsync(100);
      expect(history).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ cursor: null }));
      expect(state().messages.at(-1)).toMatchObject(scenario === "recovered"
        ? { id: "server-assistant", runId: "run-1", delivery: "persisted", content: "现在是八点", citations: [] }
        : {
            content: "", citations: [], steps: [], promptPreview: undefined,
            errorMessage: expect.stringMatching(/尚未定稿|could not be confirmed/),
          });
    },
  );

  it("distinguishes an empty image event stream from a rejected request before streaming", async () => {
    const transport = new SequentialTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    const ask = () => conversations.send(sessionId, { query: "", attachmentIds: ["image"] });
    const rejected = transport.enqueueStream();
    const initial = ask();
    rejected.reject(new Error("attachment expired"));
    await expect(initial).rejects.toThrow("attachment expired");
    expect(transport.historyCursors).toEqual([]);
    const empty = transport.enqueueStream();
    const retry = ask();
    empty.reject(new AgentStreamProtocolError("no terminal frame"));
    await expect(retry).resolves.toMatchObject({ outcome: { status: "failed" } });
    expect(transport.historyCursors).toEqual([null]);
    expect(conversations.getSessionSnapshot(sessionId).messages.at(-1)?.errorMessage)
      .toMatch(/尚未定稿|could not be confirmed/);
  });

  it("sends selected history images in order and retries a saved image-only turn with its scope", async () => {
    const transport = new SequentialTransport();
    const stream = vi.spyOn(transport, "stream");
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1");
    const first = transport.enqueueStream();
    const running = conversations.send(sessionId, {
      query: "", historyMessageId: "earlier", attachmentIds: ["second", "first"], sourceIds: ["current"],
    });
    expect(stream.mock.calls[0][0]).toMatchObject({
      historyMessageId: "earlier", attachmentIds: ["second", "first"], sourceIds: ["current"],
    });
    transport.emit(event("run.started", 0, { user_message_id: "new-user" }));
    transport.emit(event("run.completed", 1, { output: "ok", citations: [] }));
    first.resolve({ status: "completed", runId: "run-1" });
    await running;
    const second = transport.enqueueStream();
    const retry = conversations.retry(sessionId, conversations.getSessionSnapshot(sessionId).messages[1].id);
    expect(stream.mock.calls[1][0]).toMatchObject({
      historyMessageId: "new-user", attachmentIds: ["second", "first"], sourceIds: ["current"],
    });
    transport.emit(event("run.completed", 1, { output: "ok", citations: [] }, 1, "run-2"));
    second.resolve({ status: "completed", runId: "run-2" });
    await retry;
  });

  it("unifies approval and stop while rejecting stale or duplicate events", async () => {
    vi.useFakeTimers();
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });
    const running = conversations.send(sessionId, { query: "执行工具" });

    transport.emit(event("run.started", 1));
    transport.emit(event("turn.started", 2));
    transport.emit(
      event("tool.approval_required", 3, {
        tool_call_id: "tool-1",
        name: "write_note",
        label: "写入笔记",
        arguments: { title: "测试" },
        risk: "write",
      }),
    );
    expect(conversations.getSessionSnapshot(sessionId).run?.pendingApproval).toMatchObject({
      toolCallId: "tool-1",
      label: "写入笔记",
      resolving: false,
    });

    await conversations.approve(sessionId, "tool-1");
    expect(transport.approvalCalls).toEqual(["approve:tool-1"]);
    expect(conversations.getSessionSnapshot(sessionId).run?.pendingApproval).toBeNull();

    transport.emit(
      event("tool.started", 5, {
        tool_call_id: "tool-1",
        name: "write_note",
        label: "写入笔记",
      }),
    );
    transport.emit(
      event("tool.progress", 4, { tool_call_id: "tool-1", message: "陈旧进度" }),
    );
    transport.emit(
      event(
        "tool.progress",
        6,
        { tool_call_id: "tool-1", message: "错误 run" },
        1,
        "run-other",
      ),
    );
    expect(conversations.getSessionSnapshot(sessionId).run?.steps.at(-1)?.progress).toBeUndefined();

    await conversations.stop(sessionId);
    expect(transport.cancelCalls).toEqual(["run-1"]);
    expect(conversations.getSessionSnapshot(sessionId).run?.lifecycle).toBe("stopping");

    transport.emit(event("run.cancelled", 7, { error: { message: "Run cancelled" } }));
    expect(conversations.getSessionSnapshot(sessionId).error).toBe("已停止");
    transport.streamResult.resolve({ status: "cancelled", runId: "run-1" });
    await running;
    expect(conversations.getSessionSnapshot(sessionId).messages.at(-1)).toMatchObject({
      content: "",
      errorMessage: "已停止",
      delivery: "cancelled",
    });
    expect(conversations.getSessionSnapshot(sessionId).messages.at(-1)?.steps.at(-1)).toMatchObject({
      kind: "tool",
      error: "已停止",
    });
  });

  it("coalesces repeated approval actions while the first request is resolving", async () => {
    const transport = new FakeTransport();
    const pendingApproval = deferred<void>();
    transport.approvalResult = pendingApproval.promise;
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });
    const running = conversations.send(sessionId, { query: "执行工具" });

    transport.emit(
      event("tool.approval_required", 1, {
        tool_call_id: "tool-1",
        name: "write_note",
        label: "写入笔记",
      }),
    );
    const first = conversations.approve(sessionId, "tool-1");
    const repeated = conversations.approve(sessionId, "tool-1");

    await repeated;
    expect(transport.approvalCalls).toEqual(["approve:tool-1"]);
    expect(conversations.getSessionSnapshot(sessionId).run?.pendingApproval?.resolving).toBe(true);

    pendingApproval.resolve();
    await first;
    expect(conversations.getSessionSnapshot(sessionId).run?.pendingApproval).toBeNull();

    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await running;
  });

  it("accepts synthetic universe activation and tool completion at the same sequence", async () => {
    const transport = new FakeTransport();
    const activations: UniverseActivation[] = [];
    const conversations = runtime(transport, {
      onUniverseActivation: (activation) => activations.push(activation),
    });
    const sessionId = conversations.forThread("thread-1", { activate: true });
    const running = conversations.send(sessionId, { query: "查资料" });
    const activation: UniverseActivation = { query: "查资料", nodes: [], relations: [] };

    transport.emit(
      event("tool.started", 1, {
        tool_call_id: "search-1",
        name: "search_context",
        label: "检索知识库",
      }),
    );
    transport.emit(event("universe.activation", 2, activation as unknown as Record<string, unknown>));
    transport.emit(
      event("tool.completed", 2, {
        tool_call_id: "search-1",
        name: "search_context",
        duration_ms: 25,
        details: { count: 2 },
      }),
    );

    expect(activations).toEqual([activation]);
    expect(conversations.getSessionSnapshot(sessionId).run?.steps.at(-1)).toMatchObject({
      status: "done",
      count: 2,
    });

    transport.streamResult.resolve({ status: "completed", runId: "run-1" });
    await running;
  });

  it("keeps a failed bubble in history order after a subsequent successful reply", async () => {
    const transport = new SequentialTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });

    // 第一轮 QA 失败:服务端已把失败气泡持久化,并回带 message_id。
    // finishOperation 会调 ensureHistory({force:true}),这一页应带回 (user, failed-assistant)。
    transport.historyPages.push(
      page([
        persistedMessage({
          id: "server-user-1",
          role: "user",
          content: "问题一",
          created_at: "2026-07-12T00:00:00Z",
        }),
        persistedMessage({
          id: "server-failed-1",
          role: "assistant",
          content: "半句",
          created_at: "2026-07-12T00:00:01Z",
          status: "failed",
          error: { code: "llm_timeout", message: "读超时" },
        }),
      ]),
    );
    const round1 = transport.enqueueStream();
    const running1 = conversations.send(sessionId, { query: "问题一" });
    transport.emit(event("run.started", 0, { user_message_id: "server-user-1" }, 1, "run-1"));
    transport.emit(event("message.delta", 1, { role: "assistant", delta: "半句" }, 1, "run-1"));
    transport.emit(
      event(
        "run.failed",
        2,
        {
          error: { code: "llm_timeout", message: "读超时", retryable: true },
          message_id: "server-failed-1",
        },
        1,
        "run-1",
      ),
    );
    round1.resolve({
      status: "failed",
      runId: "run-1",
      messageId: "server-failed-1",
      error: { code: "llm_timeout", message: "读超时", retryable: true },
    });
    await running1.catch(() => {});

    const after1 = conversations.getSessionSnapshot(sessionId);
    expect(after1.messages.map((message) => message.id)).toEqual([
      "server-user-1",
      "server-failed-1",
    ]);
    expect(after1.messages[1]).toMatchObject({
      role: "assistant",
      delivery: "failed",
      content: "半句",
      errorMessage: "读超时",
    });

    // 第二轮 QA 成功。ensureHistory 会带回全量 [u1, failed-a1, u2, ok-a2],
    // mergeHistory 必须让失败气泡留在 u1 之后、u2 之前(bug 表现是失败气泡被顶到最底部)。
    transport.historyPages.push(
      page([
        persistedMessage({
          id: "server-user-1",
          role: "user",
          content: "问题一",
          created_at: "2026-07-12T00:00:00Z",
        }),
        persistedMessage({
          id: "server-failed-1",
          role: "assistant",
          content: "半句",
          created_at: "2026-07-12T00:00:01Z",
          status: "failed",
          error: { code: "llm_timeout", message: "读超时" },
        }),
        persistedMessage({
          id: "server-user-2",
          role: "user",
          content: "问题二",
          created_at: "2026-07-12T00:00:02Z",
        }),
        persistedMessage({
          id: "server-ok-2",
          role: "assistant",
          content: "完整答案",
          created_at: "2026-07-12T00:00:03Z",
        }),
      ]),
    );
    const round2 = transport.enqueueStream();
    const running2 = conversations.send(sessionId, { query: "问题二" });
    transport.emit(event("run.started", 0, { user_message_id: "server-user-2" }, 1, "run-2"));
    transport.emit(event("message.delta", 1, { role: "assistant", delta: "完整答案" }, 1, "run-2"));
    transport.emit(
      event(
        "run.completed",
        2,
        { output: "完整答案", citations: [], message_id: "server-ok-2" },
        1,
        "run-2",
      ),
    );
    round2.resolve({ status: "completed", runId: "run-2", messageId: "server-ok-2" });
    await running2;

    const after2 = conversations.getSessionSnapshot(sessionId);
    expect(after2.messages.map((message) => message.id)).toEqual([
      "server-user-1",
      "server-failed-1",
      "server-user-2",
      "server-ok-2",
    ]);
    expect(after2.messages[1]).toMatchObject({
      role: "assistant",
      delivery: "failed",
      errorMessage: "读超时",
    });
    expect(after2.messages.at(-1)).toMatchObject({
      role: "assistant",
      delivery: "persisted",
      content: "完整答案",
    });
    // 关键回归断言:失败气泡没有被追加到最底部。
    expect(after2.messages.at(-1)?.id).not.toBe("server-failed-1");
  });

  it("restores persisted failed bubbles on a fresh runtime (page refresh)", async () => {
    const transport = new FakeTransport();
    transport.historyPages.push(
      page([
        persistedMessage({
          id: "u1",
          role: "user",
          content: "问题一",
          created_at: "2026-07-12T00:00:00Z",
        }),
        persistedMessage({
          id: "a1",
          role: "assistant",
          content: "半句",
          created_at: "2026-07-12T00:00:01Z",
          status: "failed",
          error: { code: "llm_timeout", message: "读超时" },
        }),
        persistedMessage({
          id: "u2",
          role: "user",
          content: "问题二",
          created_at: "2026-07-12T00:00:02Z",
        }),
        persistedMessage({
          id: "a2",
          role: "assistant",
          content: "完整答案",
          created_at: "2026-07-12T00:00:03Z",
        }),
      ]),
    );
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });
    await conversations.ensureHistory(sessionId);

    const snapshot = conversations.getSessionSnapshot(sessionId);
    expect(snapshot.messages.map((message) => message.id)).toEqual(["u1", "a1", "u2", "a2"]);
    expect(snapshot.messages[1]).toMatchObject({
      role: "assistant",
      delivery: "failed",
      content: "半句",
      errorMessage: "读超时",
    });
    expect(snapshot.messages[3]).toMatchObject({
      role: "assistant",
      delivery: "persisted",
      content: "完整答案",
    });
  });

  it("aborts owned work only when the runtime is disposed", () => {
    const transport = new FakeTransport();
    const conversations = runtime(transport);
    const sessionId = conversations.forThread("thread-1", { activate: true });
    void conversations.send(sessionId, { query: "长任务" });

    const unsubscribe = conversations.subscribeSession(sessionId, () => {});
    unsubscribe();
    expect(transport.streamSignal?.aborted).toBe(false);

    conversations.dispose();
    expect(transport.streamSignal?.aborted).toBe(true);
  });
});
