import {
  citationsFromArtifacts,
  mergeCitations,
  objectValue,
  reduceAgentRunSteps,
  settleActiveSteps,
  type LiveStep,
} from "./agent-run-activity";
import { AgentStreamProtocolError, type AgentEvent, type AgentRunOutcome } from "./sse";
import { clientErrorMessage, serverErrorMessage } from "../i18n/client-errors";
import type {
  Citation,
  Message,
  MessageAttachment,
  MessagePage,
  MessageSourceScope,
  MessageStep,
  UniverseActivation,
} from "./types";

const HISTORY_PAGE_FLOOR = 40;
const DEFAULT_MAX_MESSAGES_PER_SESSION = 200;

export interface ConversationTransport {
  createThread(input: {
    agentId: string;
    title: string;
    signal: AbortSignal;
  }): Promise<{ id: string }>;
  listMessages(input: {
    agentId: string;
    threadId: string;
    cursor?: string | null;
    signal: AbortSignal;
  }): Promise<MessagePage>;
  stream(input: {
    agentId: string;
    threadId: string;
    query: string;
    attachmentIds?: string[];
    historyMessageId?: string;
    sourceIds?: string[];
    knowledgeOnly?: boolean;
    webEnabled: boolean;
    onEvent: (event: AgentEvent) => void;
    signal: AbortSignal;
  }): Promise<AgentRunOutcome>;
  cancelRun(input: { agentId: string; threadId: string; runId: string }): Promise<unknown>;
  approveTool(input: {
    agentId: string;
    threadId: string;
    runId: string;
    toolCallId: string;
  }): Promise<unknown>;
  rejectTool(input: {
    agentId: string;
    threadId: string;
    runId: string;
    toolCallId: string;
    reason: string;
  }): Promise<unknown>;
  deleteMessage?(input: {
    agentId: string;
    threadId: string;
    messageId: string;
  }): Promise<unknown>;
}

export type ConversationDelivery =
  | "persisted"
  | "pending"
  | "streaming"
  | "complete"
  | "failed"
  | "cancelled";

/** The ask endpoint accepts up to eight IDs, even with a larger retrieval pool. */
export function conversationSourceLimit(configured = 8): number {
  return Math.min(8, configured);
}

export interface ConversationMessage {
  id: string;
  replyToId?: string;
  /** A server ID is independent of whether generation succeeded. */
  persisted?: boolean;
  runId?: string;
  threadId: string | null;
  role: "user" | "assistant" | "system";
  content: string;
  citations: Citation[];
  attachments: MessageAttachment[];
  sourceScope?: MessageSourceScope[] | null;
  steps: MessageStep[];
  createdAt: string;
  delivery: ConversationDelivery;
  promptPreview?: string;
  universeActivation?: UniverseActivation;
  /** 失败/取消时的可读错误文本。UI 用它在气泡内展示错误说明。 */
  errorMessage?: string;
}

export type ConversationHistoryStatus = "idle" | "loading" | "ready" | "error";

export interface ConversationHistoryState {
  status: ConversationHistoryStatus;
  requestId: number;
  hasMore: boolean;
  nextCursor: string | null;
  error: string | null;
}

export interface ConversationToolApproval {
  toolCallId: string;
  label: string;
  risk: string;
  arguments: Record<string, unknown>;
  resolving: boolean;
}

export interface ConversationRunState {
  requestId: string;
  runId: string | null;
  lifecycle: "preparing" | "running" | "stopping";
  startedAt: number;
  assistantMessageId: string;
  steps: LiveStep[];
  pendingApproval: ConversationToolApproval | null;
}

export interface ConversationSessionSnapshot {
  sessionId: string;
  agentId: string;
  threadId: string | null;
  messages: ConversationMessage[];
  history: ConversationHistoryState;
  run: ConversationRunState | null;
  error: string | null;
}

export interface ConversationIndexEntry {
  sessionId: string;
  threadId: string | null;
  running: boolean;
  startedAt: number | null;
}

export interface ConversationIndexSnapshot {
  activeSessionId: string | null;
  activeRunSessionId: string | null;
  sessions: ConversationIndexEntry[];
}

export interface ConversationSendInput {
  query: string;
  attachmentIds?: string[];
  historyMessageId?: string;
  sourceIds?: string[];
  sourceScope?: MessageSourceScope[];
  knowledgeOnly?: boolean;
  webEnabled?: boolean;
  title?: string;
  onAccepted?: () => void;
}

export interface ConversationSendResult {
  threadId: string;
  outcome: AgentRunOutcome;
}

export interface ConversationRuntimeCallbacks {
  onActivity?: () => void | Promise<void>;
  onUniverseActivation?: (activation: UniverseActivation) => void;
}

export interface ConversationRuntimeOptions extends ConversationRuntimeCallbacks {
  agentId: string;
  transport: ConversationTransport;
  flushIntervalMs?: number;
  stopGraceMs?: number;
  maxSessions?: number;
  maxMessagesPerSession?: number;
  now?: () => number;
  createId?: (prefix: string) => string;
}

interface SessionRecord {
  snapshot: ConversationSessionSnapshot;
  listeners: Set<() => void>;
  lastAccess: number;
}

interface HistoryOperation {
  requestId: number;
  controller: AbortController;
}

interface ActiveOperation {
  sessionId: string;
  onAccepted?: () => void;
  requestId: string;
  userMessageId: string;
  assistantMessageId: string;
  controller: AbortController;
  runId: string | null;
  lastSequence: number;
  seenTypesAtLastSequence: Set<string>;
  pendingTokens: string;
  flushTimer: ReturnType<typeof setTimeout> | null;
  stopTimer: ReturnType<typeof setTimeout> | null;
  stopRequested: boolean;
  imageOutput: "pending" | "confirmed" | "unconfirmed" | null;
}

export class ConversationBusyError extends Error {
  constructor() {
    super(clientErrorMessage("conversationBusy"));
    this.name = "ConversationBusyError";
  }
}

export class ConversationDisposedError extends Error {
  constructor() {
    super("Conversation runtime has been disposed");
    this.name = "ConversationDisposedError";
  }
}

function errorMessage(reason: unknown, fallback: string): string {
  return reason instanceof Error && reason.message ? reason.message : fallback;
}

function isAbortError(reason: unknown): boolean {
  return reason instanceof DOMException
    ? reason.name === "AbortError"
    : reason instanceof Error && reason.name === "AbortError";
}

function normalizeMessage(message: Message): ConversationMessage {
  const status = message.status ?? "ok";
  const delivery: ConversationDelivery =
    status === "failed" ? "failed" : status === "cancelled" ? "cancelled" : "persisted";
  const errorMessage =
    status !== "ok" && message.error && typeof message.error.message === "string" && message.error.message
      ? serverErrorMessage(message.error.code, message.error.message)
      : status === "cancelled" ? clientErrorMessage("stopped")
        : status === "failed" ? clientErrorMessage("generationFailed") : undefined;
  return {
    id: message.id,
    replyToId: message.reply_to_id ?? undefined,
    persisted: Boolean(message.id),
    threadId: message.thread_id,
    runId: message.run_id ?? undefined,
    role: message.role,
    content: message.content,
    citations: citationsFromArtifacts({ citations: message.citations }),
    attachments: Array.isArray(message.attachments) ? message.attachments : [],
    sourceScope: message.source_scope ?? null,
    steps: Array.isArray(message.steps) ? message.steps : [],
    promptPreview:
      typeof message.prompt_preview === "string" && message.prompt_preview
        ? message.prompt_preview
        : undefined,
    createdAt: message.created_at,
    delivery,
    errorMessage,
  };
}

function persistentSteps(steps: LiveStep[]): MessageStep[] {
  return steps.map((step) => {
    const persisted: Partial<LiveStep> = { ...step };
    delete persisted.id;
    delete persisted.status;
    delete persisted.startedAt;
    delete persisted.progress;
    return persisted as MessageStep;
  });
}

function discardPreview(message: ConversationMessage, content = ""): ConversationMessage {
  return {
    ...message,
    content,
    citations: [],
    steps: [],
    promptPreview: undefined,
    universeActivation: undefined,
  };
}

function updateMessage(
  messages: ConversationMessage[],
  id: string,
  update: (message: ConversationMessage) => ConversationMessage,
): ConversationMessage[] {
  const index = messages.findIndex((message) => message.id === id);
  if (index < 0) return messages;
  const next = [...messages];
  next[index] = update(messages[index]);
  return next;
}

function mergeHistory(
  persisted: ConversationMessage[],
  current: ConversationMessage[],
): ConversationMessage[] {
  const uniquePersisted: ConversationMessage[] = [];
  const ids = new Set<string>();
  const currentById = new Map(current.map((message) => [message.id, message]));
  persisted.forEach((message) => {
    if (ids.has(message.id)) return;
    ids.add(message.id);
    const local = currentById.get(message.id);
    uniquePersisted.push(
      local
        ? {
            ...message,
            promptPreview: local.promptPreview,
            universeActivation: local.universeActivation,
          }
        : message,
    );
  });
  const local = current.filter(
    (message) =>
      // 只有真正“进行中”的本地气泡才保留：complete/failed/cancelled 一旦被后端确认落库
      // （outcome.messageId 存在），会经 finishOperation 改写 id 后走 uniquePersisted 分支合并；
      // 未落库的终态气泡由 finishOperation 直接跳过 ensureHistory({force:true}) 兜底，
      // 因此这里不需要留在 local。
      (message.delivery === "pending" || message.delivery === "streaming") &&
      !ids.has(message.id),
  );
  return [...uniquePersisted, ...local];
}

function prependHistory(
  older: ConversationMessage[],
  current: ConversationMessage[],
): ConversationMessage[] {
  const ids = new Set(current.map((message) => message.id));
  const uniqueOlder: ConversationMessage[] = [];
  older.forEach((message) => {
    if (ids.has(message.id)) return;
    ids.add(message.id);
    uniqueOlder.push(message);
  });
  return [...uniqueOlder, ...current];
}

export class ConversationRuntime {
  readonly agentId: string;

  private readonly transport: ConversationTransport;
  private readonly flushIntervalMs: number;
  private readonly stopGraceMs: number;
  private readonly maxSessions: number;
  private readonly maxMessagesPerSession: number;
  private readonly now: () => number;
  private readonly createId: (prefix: string) => string;
  private callbacks: ConversationRuntimeCallbacks;
  private sessions = new Map<string, SessionRecord>();
  private sessionsByThread = new Map<string, string>();
  private historyOperations = new Map<string, HistoryOperation>();
  private indexListeners = new Set<() => void>();
  private indexSnapshot: ConversationIndexSnapshot = {
    activeSessionId: null,
    activeRunSessionId: null,
    sessions: [],
  };
  private activeOperation: ActiveOperation | null = null;
  private retryController: AbortController | null = null;
  private activeSessionId: string | null = null;
  private serial = 0;
  private accessSerial = 0;
  private disposed = false;

  constructor(options: ConversationRuntimeOptions) {
    this.agentId = options.agentId;
    this.transport = options.transport;
    this.flushIntervalMs = Math.max(0, options.flushIntervalMs ?? 50);
    this.stopGraceMs = Math.max(0, options.stopGraceMs ?? 5_000);
    this.maxSessions = Math.max(1, Math.floor(options.maxSessions ?? 12));
    this.maxMessagesPerSession = Math.max(
      HISTORY_PAGE_FLOOR,
      Math.floor(options.maxMessagesPerSession ?? DEFAULT_MAX_MESSAGES_PER_SESSION),
    );
    this.now = options.now ?? Date.now;
    this.createId = options.createId ?? ((prefix) => `${prefix}-${this.now()}-${++this.serial}`);
    this.callbacks = {
      onActivity: options.onActivity,
      onUniverseActivation: options.onUniverseActivation,
    };
  }

  setCallbacks(callbacks: ConversationRuntimeCallbacks): void {
    this.callbacks = callbacks;
  }

  createDraft(options: { activate?: boolean } = {}): string {
    this.assertAvailable();
    const sessionId = this.createId("conversation");
    this.sessions.set(sessionId, {
      snapshot: this.initialSnapshot(sessionId, null),
      listeners: new Set(),
      lastAccess: ++this.accessSerial,
    });
    if (options.activate !== false || this.activeSessionId === null) {
      this.activeSessionId = sessionId;
    }
    this.pruneSessions();
    this.refreshIndex();
    return sessionId;
  }

  forThread(threadId: string, options: { activate?: boolean } = {}): string {
    this.assertAvailable();
    const existing = this.sessionsByThread.get(threadId);
    if (existing) {
      this.touch(existing);
      if (options.activate) this.activate(existing);
      return existing;
    }
    const sessionId = this.createId("conversation");
    this.sessions.set(sessionId, {
      snapshot: this.initialSnapshot(sessionId, threadId),
      listeners: new Set(),
      lastAccess: ++this.accessSerial,
    });
    this.sessionsByThread.set(threadId, sessionId);
    if (options.activate || this.activeSessionId === null) this.activeSessionId = sessionId;
    this.pruneSessions();
    this.refreshIndex();
    return sessionId;
  }

  activate(sessionId: string): void {
    this.record(sessionId);
    this.touch(sessionId);
    if (this.activeSessionId === sessionId) return;
    this.activeSessionId = sessionId;
    this.pruneSessions();
    this.refreshIndex();
  }

  getSessionSnapshot(sessionId: string): ConversationSessionSnapshot {
    return this.record(sessionId).snapshot;
  }

  subscribeSession(sessionId: string, listener: () => void): () => void {
    const record = this.record(sessionId);
    this.touch(sessionId);
    record.listeners.add(listener);
    return () => {
      record.listeners.delete(listener);
      this.pruneSessions();
      this.refreshIndex();
    };
  }

  getIndexSnapshot = (): ConversationIndexSnapshot => this.indexSnapshot;

  subscribeIndex = (listener: () => void): (() => void) => {
    this.indexListeners.add(listener);
    return () => this.indexListeners.delete(listener);
  };

  async ensureHistory(sessionId: string, options: { force?: boolean } = {}): Promise<void> {
    this.assertAvailable();
    const current = this.record(sessionId).snapshot;
    if (!current.threadId) {
      this.updateSession(sessionId, (snapshot) => ({
        ...snapshot,
        history: { ...snapshot.history, status: "ready", error: null },
      }));
      return;
    }
    if (!options.force && (current.history.status === "loading" || current.history.status === "ready")) {
      return;
    }
    await this.loadHistoryPage(sessionId, null, "replace");
  }

  async loadOlder(sessionId: string): Promise<void> {
    this.assertAvailable();
    const current = this.record(sessionId).snapshot;
    if (current.messages.length >= this.maxMessagesPerSession) {
      this.updateSession(sessionId, (snapshot) => ({
        ...snapshot,
        history: {
          ...snapshot.history,
          status: "ready",
          hasMore: false,
          nextCursor: null,
          error: null,
        },
      }));
      return;
    }
    if (
      !current.threadId ||
      current.history.status === "loading" ||
      !current.history.hasMore ||
      !current.history.nextCursor
    ) {
      return;
    }
    await this.loadHistoryPage(sessionId, current.history.nextCursor, "prepend");
  }

  private async loadHistoryPage(
    sessionId: string,
    cursor: string | null,
    mode: "replace" | "prepend",
    recoverAfterUserId?: string,
  ): Promise<void> {
    const current = this.record(sessionId).snapshot;
    if (!current.threadId) return;
    const previous = this.historyOperations.get(sessionId);
    previous?.controller.abort();
    const controller = new AbortController();
    const requestId = current.history.requestId + 1;
    this.historyOperations.set(sessionId, { requestId, controller });
    this.updateSession(sessionId, (snapshot) => ({
      ...snapshot,
      history: {
        ...snapshot.history,
        requestId,
        status: "loading",
        error: null,
      },
    }));

    try {
      const page = await this.transport.listMessages({
        agentId: this.agentId,
        threadId: current.threadId,
        cursor,
        signal: controller.signal,
      });
      if (!this.isCurrentHistory(sessionId, requestId)) return;
      const persisted = page.items.map(normalizeMessage);
      this.updateSession(sessionId, (snapshot) => {
        // A disconnect can precede persistence. Concurrent turns may finish out of order.
        if (recoverAfterUserId) {
          const index = page.items.findIndex(
            (message) => message.role === "user" && message.id === recoverAfterUserId,
          );
          const question = page.items[index];
          const next = page.items[index + 1];
          const answered = question?.run_id
            ? page.items.some((m) =>
                m.role === "assistant" && m.reply_to_id === question.id && m.run_id === question.run_id,
              )
            : question && next?.role === "assistant" && !next.reply_to_id; // Older servers lack turn IDs.
          if (!answered) {
            return { ...snapshot, history: { ...snapshot.history, status: "ready" } };
          }
        }
        const currentIds = new Set(snapshot.messages.map((message) => message.id));
        const merged =
          mode === "prepend"
            ? prependHistory(persisted, snapshot.messages)
            : mergeHistory(persisted, snapshot.messages);
        const messages = this.boundMessages(sessionId, merged);
        const addedMessage =
          mode === "replace" || persisted.some((message) => !currentIds.has(message.id));
        const canContinue = addedMessage && page.has_more && Boolean(page.next_cursor);
        return {
          ...snapshot,
          error: recoverAfterUserId && !snapshot.run ? null : snapshot.error,
          messages,
          history: {
            requestId,
            status: "ready",
            hasMore: canContinue,
            nextCursor: canContinue ? page.next_cursor : null,
            error: null,
          },
        };
      });
    } catch (reason) {
      if (!this.isCurrentHistory(sessionId, requestId) || isAbortError(reason)) return;
      this.updateSession(sessionId, (snapshot) => ({
        ...snapshot,
        history: {
          ...snapshot.history,
          status: "error",
          error: errorMessage(reason, clientErrorMessage("historyLoadFailed")),
        },
      }));
    } finally {
      const operation = this.historyOperations.get(sessionId);
      if (operation?.requestId === requestId) this.historyOperations.delete(sessionId);
      this.pruneSessions();
    }
  }

  async send(sessionId: string, input: ConversationSendInput): Promise<ConversationSendResult> {
    this.assertAvailable();
    this.record(sessionId);
    const query = input.query.trim();
    const attachmentIds = [...(input.attachmentIds ?? [])];
    const sourceScope = (input.sourceScope ?? input.sourceIds?.map((id) => ({ id, name: id })) ?? [])
      .map((source) => ({ ...source }));
    if (!query && !attachmentIds.length) {
      throw new Error(clientErrorMessage("queryOrAttachmentRequired"));
    }
    if (this.activeOperation || this.retryController) throw new ConversationBusyError();
    if (sourceScope.length > conversationSourceLimit()) {
      throw new Error(clientErrorMessage("sourceLimit", { count: conversationSourceLimit() }));
    }

    const startedAt = this.now();
    const requestId = this.createId("request");
    const userMessageId = this.createId("local-user");
    const assistantMessageId = this.createId("local-assistant");
    const controller = new AbortController();
    const operation: ActiveOperation = {
      sessionId,
      onAccepted: input.onAccepted,
      requestId,
      userMessageId,
      assistantMessageId,
      controller,
      runId: null,
      lastSequence: -1,
      seenTypesAtLastSequence: new Set(),
      pendingTokens: "",
      flushTimer: null,
      stopTimer: null,
      stopRequested: false,
      imageOutput: attachmentIds.length ? "pending" : null,
    };
    this.activeOperation = operation;
    this.touch(sessionId);

    this.updateSession(
      sessionId,
      (snapshot) => ({
        ...snapshot,
        error: null,
        messages: this.boundMessages(sessionId, [
          ...snapshot.messages,
          {
            id: userMessageId,
            threadId: snapshot.threadId,
            role: "user",
            content: query,
            citations: [],
            attachments: attachmentIds.map((id) => ({ id })),
            sourceScope,
            steps: [],
            createdAt: new Date(startedAt).toISOString(),
            delivery: "pending",
          },
          {
            id: assistantMessageId,
            threadId: snapshot.threadId,
            role: "assistant",
            content: "",
            citations: [],
            attachments: [],
            steps: [],
            createdAt: new Date(startedAt).toISOString(),
            delivery: "streaming",
          },
        ]),
        run: {
          requestId,
          runId: null,
          lifecycle: "preparing",
          startedAt,
          assistantMessageId,
          steps: [],
          pendingApproval: null,
        },
      }),
      true,
    );

    try {
      let snapshot = this.getSessionSnapshot(sessionId);
      if (!snapshot.threadId) {
        const thread = await this.transport.createThread({
          agentId: this.agentId,
          title: (input.title ?? query).slice(0, 80) || clientErrorMessage("newConversation"),
          signal: controller.signal,
        });
        if (!this.isCurrentOperation(operation)) throw new DOMException("Aborted", "AbortError");
        this.bindThread(sessionId, thread.id);
        snapshot = this.getSessionSnapshot(sessionId);
        this.notifyActivity();
      }
      const threadId = snapshot.threadId;
      if (!threadId) throw new Error(clientErrorMessage("conversationCreateFailed"));

      this.updateSession(sessionId, (current) =>
        current.run?.requestId === requestId
          ? { ...current, run: { ...current.run, lifecycle: "running" } }
          : current,
      );
      const outcome = await this.transport.stream({
        agentId: this.agentId,
        threadId,
        query,
        attachmentIds: attachmentIds.length ? attachmentIds : undefined,
        historyMessageId: input.historyMessageId,
        sourceIds: sourceScope.length ? sourceScope.map((source) => source.id) : undefined,
        knowledgeOnly: input.knowledgeOnly,
        webEnabled: input.webEnabled === true,
        onEvent: (event) => this.handleEvent(operation, event),
        signal: controller.signal,
      });
      if (outcome.status === "completed" && this.isCurrentOperation(operation)) {
        operation.onAccepted?.();
      }
      await this.finishOperation(operation, outcome);
      return { threadId, outcome };
    } catch (reason) {
      const cancelled = operation.stopRequested || isAbortError(reason);
      if (operation.imageOutput === "pending"
        && (operation.lastSequence >= 0 || reason instanceof AgentStreamProtocolError)) {
        operation.imageOutput = "unconfirmed";
      }
      const unconfirmed = operation.imageOutput === "unconfirmed";
      const outcome: AgentRunOutcome = cancelled
        ? { status: "cancelled", runId: operation.runId ?? "" }
        : {
            status: "failed",
            runId: operation.runId ?? "",
            error: {
              code: "stream_error",
              message: unconfirmed ? clientErrorMessage("imageAnswerUnconfirmed")
                : errorMessage(reason, clientErrorMessage("connectionInterrupted")),
            },
          };
      await this.finishOperation(operation, outcome);
      // A network failure mid-answer has its own recoverable bubble. Do not
      // also show a raw transport error after a successful history refresh.
      if (cancelled || unconfirmed) {
        const threadId = this.getSessionSnapshot(sessionId).threadId;
        if (!threadId) throw reason;
        return { threadId, outcome };
      }
      throw reason;
    }
  }

  async stop(sessionId: string): Promise<void> {
    this.assertAvailable();
    const operation = this.activeOperation;
    if (!operation || operation.sessionId !== sessionId) return;
    operation.stopRequested = true;
    this.updateSession(sessionId, (snapshot) =>
      snapshot.run?.requestId === operation.requestId
        ? { ...snapshot, run: { ...snapshot.run, lifecycle: "stopping" } }
        : snapshot,
    );
    const snapshot = this.getSessionSnapshot(sessionId);
    if (!snapshot.threadId || !operation.runId) {
      operation.controller.abort();
      return;
    }
    try {
      await this.transport.cancelRun({
        agentId: this.agentId,
        threadId: snapshot.threadId,
        runId: operation.runId,
      });
      if (!this.isCurrentOperation(operation)) return;
      operation.stopTimer = setTimeout(() => operation.controller.abort(), this.stopGraceMs);
    } catch (reason) {
      operation.controller.abort();
      throw reason;
    }
  }

  async approve(sessionId: string, toolCallId: string): Promise<void> {
    await this.resolveApproval(sessionId, toolCallId, true);
  }

  async reject(
    sessionId: string,
    toolCallId: string,
    reason = clientErrorMessage("userRejected"),
  ): Promise<void> {
    await this.resolveApproval(sessionId, toolCallId, false, reason);
  }

  async retry(
    sessionId: string,
    assistantMessageId: string,
    options: { fallbackScope?: MessageSourceScope[]; webEnabled?: boolean; sourceLimit?: number } = {},
  ): Promise<ConversationSendResult> {
    this.assertAvailable();
    if (this.activeOperation || this.retryController) throw new ConversationBusyError();
    const snapshot = this.getSessionSnapshot(sessionId);
    const index = snapshot.messages.findIndex((message) => message.id === assistantMessageId);
    if (index < 0) throw new Error(clientErrorMessage("messageMissing"));
    const { replyToId } = snapshot.messages[index];
    let user = replyToId
      ? snapshot.messages.find((message) => message.role === "user" && message.id === replyToId)
      : snapshot.messages.slice(0, index).reverse().find((message) => message.role === "user");
    if (!user && replyToId && snapshot.threadId) {
      // Fetch the linked turn without scrolling or replacing the visible window.
      // At the window limit, history no longer exposes its next cursor.
      const controller = new AbortController();
      const selection = this.activeSessionId;
      this.retryController = controller;
      const seen = new Set<string | null>();
      let cursor = snapshot.history.nextCursor;
      try {
        while (!seen.has(cursor)) {
          seen.add(cursor);
          const page = await this.transport.listMessages({
            agentId: this.agentId, threadId: snapshot.threadId, cursor, signal: controller.signal,
          });
          this.assertAvailable();
          const current = this.getSessionSnapshot(sessionId);
          if (this.activeSessionId !== selection || current.threadId !== snapshot.threadId
            || !current.messages.some((m) => m.id === assistantMessageId && m.replyToId === replyToId)) {
            throw new Error(clientErrorMessage("messageMissing"));
          }
          const linked = page.items.find((message) => message.role === "user" && message.id === replyToId);
          if (linked) {
            user = normalizeMessage(linked);
            break;
          }
          if (!page.has_more || !page.next_cursor) break;
          cursor = page.next_cursor;
        }
      } finally {
        this.retryController = null;
      }
    }
    if (!user) throw new Error(clientErrorMessage("originalQuestionMissing"));
    const sourceScope = user.sourceScope ?? options.fallbackScope;
    const limit = conversationSourceLimit(options.sourceLimit);
    if (sourceScope && sourceScope.length > limit) {
      throw new Error(clientErrorMessage("sourceLimit", { count: limit }));
    }
    return this.send(sessionId, {
      query: user.content,
      attachmentIds: user.attachments.map(({ id }) => id),
      historyMessageId: user.attachments.length ? user.id : undefined,
      sourceScope,
      webEnabled: options.webEnabled,
    });
  }

  async deleteMessage(sessionId: string, messageId: string): Promise<void> {
    this.assertAvailable();
    const snapshot = this.getSessionSnapshot(sessionId);
    if (!snapshot.threadId) throw new Error(clientErrorMessage("conversationNotCreated"));
    if (!this.transport.deleteMessage) {
      throw new Error(clientErrorMessage("deleteMessageUnsupported"));
    }
    await this.transport.deleteMessage({
      agentId: this.agentId,
      threadId: snapshot.threadId,
      messageId,
    });
    this.updateSession(sessionId, (current) => ({
      ...current,
      messages: current.messages.filter((message) => message.id !== messageId),
    }));
    this.notifyActivity();
    this.pruneSessions();
  }

  dispose(): void {
    if (this.disposed) return;
    this.disposed = true;
    this.retryController?.abort();
    this.historyOperations.forEach((operation) => operation.controller.abort());
    this.historyOperations.clear();
    const operation = this.activeOperation;
    this.activeOperation = null;
    if (operation) {
      operation.controller.abort();
      if (operation.flushTimer) clearTimeout(operation.flushTimer);
      if (operation.stopTimer) clearTimeout(operation.stopTimer);
    }
    this.sessions.forEach((record) => record.listeners.clear());
    this.indexListeners.clear();
  }

  private initialSnapshot(sessionId: string, threadId: string | null): ConversationSessionSnapshot {
    return {
      sessionId,
      agentId: this.agentId,
      threadId,
      messages: [],
      history: {
        status: "idle",
        requestId: 0,
        hasMore: false,
        nextCursor: null,
        error: null,
      },
      run: null,
      error: null,
    };
  }

  private bindThread(sessionId: string, threadId: string): void {
    const mapped = this.sessionsByThread.get(threadId);
    if (mapped && mapped !== sessionId) {
      throw new Error(clientErrorMessage("threadAlreadyBound"));
    }
    const snapshot = this.getSessionSnapshot(sessionId);
    if (snapshot.threadId && snapshot.threadId !== threadId) {
      this.sessionsByThread.delete(snapshot.threadId);
    }
    this.sessionsByThread.set(threadId, sessionId);
    this.updateSession(
      sessionId,
      (current) => ({
        ...current,
        threadId,
        messages: current.messages.map((message) => ({ ...message, threadId })),
      }),
      true,
    );
  }

  private handleEvent(operation: ActiveOperation, event: AgentEvent): void {
    if (!this.isCurrentOperation(operation)) return;
    if (event.sequence < operation.lastSequence) return;
    if (
      event.sequence === operation.lastSequence &&
      operation.seenTypesAtLastSequence.has(event.type)
    ) {
      return;
    }
    if (operation.runId && event.run_id !== operation.runId) return;
    if (event.sequence > operation.lastSequence) {
      operation.lastSequence = event.sequence;
      operation.seenTypesAtLastSequence.clear();
    }
    operation.seenTypesAtLastSequence.add(event.type);
    if (!operation.runId && event.run_id) operation.runId = event.run_id;

    const snapshot = this.getSessionSnapshot(operation.sessionId);
    if (!snapshot.run || snapshot.run.requestId !== operation.requestId) return;
    const interrupted = event.type === "run.failed" || event.type === "run.cancelled";
    const terminal = event.type === "run.completed" || interrupted;
    const invalidated = terminal && event.payload.image_sources_invalidated === true;
    if (terminal && operation.imageOutput) {
      operation.imageOutput = !invalidated && event.payload.output_unconfirmed === true
        ? "unconfirmed"
        : "confirmed";
    }
    const discard = invalidated || operation.imageOutput === "unconfirmed";
    const hasCanonicalCitations = Array.isArray(event.payload.citations);
    const output = interrupted ? event.payload.partial_output : event.payload.output;
    // Older servers sent an empty partial_output even after streaming text.
    const canonicalOutput = terminal && typeof output === "string"
      && (!interrupted || output !== "" || hasCanonicalCitations)
      ? output
      : null;
    const resetAssistant =
      (event.type === "message.started" && event.payload.role === "assistant")
      || (event.type === "message.completed" && event.payload.has_tool_calls === true
        && objectValue(event.payload.message).role === "assistant");
    const nextSteps = discard ? [] : reduceAgentRunSteps(snapshot.run.steps, event, this.now());
    let messages = snapshot.messages;
    let pendingApproval = snapshot.run.pendingApproval;
    let error = snapshot.error;

    if (discard || resetAssistant || canonicalOutput !== null) {
      if (operation.flushTimer) clearTimeout(operation.flushTimer);
      operation.flushTimer = null;
      operation.pendingTokens = "";
    }

    if (discard) {
      // Drop stale evidence immediately, even if history cannot be refreshed.
      pendingApproval = null;
      messages = updateMessage(messages, operation.assistantMessageId, (message) =>
        discardPreview(message, invalidated && typeof output === "string" ? output : ""),
      );
    } else if (resetAssistant) {
      messages = updateMessage(messages, operation.assistantMessageId, (message) => ({
        ...message, content: "",
      }));
    } else if (event.type === "run.started") {
      operation.onAccepted?.();
      operation.onAccepted = undefined;
      if (Array.isArray(event.payload.source_scope)) {
        messages = updateMessage(messages, operation.userMessageId, (message) => ({
          ...message,
          sourceScope: event.payload.source_scope as MessageSourceScope[],
        }));
      }
      const persistedUserId = event.payload.user_message_id;
      if (typeof persistedUserId === "string" && persistedUserId) {
        messages = updateMessage(messages, operation.userMessageId, (message) => ({
          ...message,
          id: persistedUserId,
          persisted: true,
        }));
        operation.userMessageId = persistedUserId;
        this.notifyActivity();
      }
      const citations = citationsFromArtifacts({ citations: event.payload.citations });
      if (citations.length) {
        messages = updateMessage(messages, operation.assistantMessageId, (message) => ({
          ...message,
          citations: mergeCitations(message.citations, citations),
        }));
      }
    } else if (terminal) {
      const citations = citationsFromArtifacts({ citations: event.payload.citations });
      if (
        canonicalOutput !== null
        || hasCanonicalCitations
        || typeof event.payload.prompt_preview === "string"
      ) {
        messages = updateMessage(messages, operation.assistantMessageId, (message) => ({
          ...message,
          content: canonicalOutput ?? message.content,
          citations: hasCanonicalCitations ? citations : message.citations,
          promptPreview:
            typeof event.payload.prompt_preview === "string"
              ? event.payload.prompt_preview
              : message.promptPreview,
        }));
      }
    } else if (event.type === "tool.completed") {
      const citations = citationsFromArtifacts(event.payload.artifacts);
      if (citations.length) {
        messages = updateMessage(messages, operation.assistantMessageId, (message) => ({
          ...message,
          citations: mergeCitations(message.citations, citations),
        }));
      }
      const id = String(event.payload.tool_call_id ?? "");
      if (pendingApproval?.toolCallId === id) pendingApproval = null;
    } else if (event.type === "tool.failed") {
      const id = String(event.payload.tool_call_id ?? "");
      if (pendingApproval?.toolCallId === id) pendingApproval = null;
    } else if (event.type === "tool.approval_required") {
      pendingApproval = {
        toolCallId: String(event.payload.tool_call_id ?? ""),
        label: String(event.payload.label ?? event.payload.name ?? clientErrorMessage("tool")),
        risk: String(event.payload.risk ?? "write"),
        arguments: objectValue(event.payload.arguments),
        resolving: false,
      };
    } else if (event.type === "tool.started") {
      const id = String(event.payload.tool_call_id ?? "");
      if (pendingApproval?.toolCallId === id) pendingApproval = null;
    } else if (event.type === "message.delta"
      && (event.payload.role === undefined || event.payload.role === "assistant")) {
      operation.pendingTokens += String(event.payload.delta ?? "");
      this.scheduleTokenFlush(operation);
    } else if (event.type === "universe.activation") {
      const activation = event.payload as unknown as UniverseActivation;
      messages = updateMessage(messages, operation.assistantMessageId, (message) => ({
        ...message,
        universeActivation: activation,
      }));
      try {
        this.callbacks.onUniverseActivation?.(activation);
      } catch {
        // Universe projection is a secondary consumer of the conversation run.
      }
    }
    if (operation.imageOutput === "unconfirmed") {
      error = clientErrorMessage("imageAnswerUnconfirmed");
    } else if (interrupted) {
      const failure = objectValue(event.payload.error);
      error =
        event.type === "run.cancelled"
          ? clientErrorMessage("stopped")
          : String(failure.message ?? clientErrorMessage("generationFailed"));
    }

    const runId = operation.runId ?? snapshot.run.runId;
    const changed =
      nextSteps !== snapshot.run.steps ||
      messages !== snapshot.messages ||
      pendingApproval !== snapshot.run.pendingApproval ||
      error !== snapshot.error ||
      runId !== snapshot.run.runId;
    if (!changed) return;
    this.updateSession(operation.sessionId, (current) =>
      current.run?.requestId === operation.requestId
        ? {
            ...current,
            messages,
            error,
            run: {
              ...current.run,
              runId,
              steps: nextSteps,
              pendingApproval,
            },
          }
        : current,
    );
  }

  private scheduleTokenFlush(operation: ActiveOperation): void {
    if (operation.flushTimer || !operation.pendingTokens) return;
    operation.flushTimer = setTimeout(() => {
      operation.flushTimer = null;
      this.flushTokens(operation);
    }, this.flushIntervalMs);
  }

  private flushTokens(operation: ActiveOperation): void {
    if (!this.isCurrentOperation(operation)) {
      operation.pendingTokens = "";
      return;
    }
    const tokens = operation.pendingTokens;
    if (!tokens) return;
    operation.pendingTokens = "";
    this.updateSession(operation.sessionId, (snapshot) => ({
      ...snapshot,
      messages: updateMessage(snapshot.messages, operation.assistantMessageId, (message) => ({
        ...message,
        content: message.content + tokens,
        delivery: "streaming",
      })),
    }));
  }

  private boundMessages(
    sessionId: string,
    messages: ConversationMessage[],
  ): ConversationMessage[] {
    const seen = new Set<string>();
    const uniqueReversed: ConversationMessage[] = [];
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (seen.has(message.id)) continue;
      seen.add(message.id);
      uniqueReversed.push(message);
    }
    const unique = uniqueReversed.reverse();
    if (unique.length <= this.maxMessagesPerSession) return unique;

    const protectedIds = new Set<string>();
    if (this.activeOperation?.sessionId === sessionId) {
      protectedIds.add(this.activeOperation.userMessageId);
      protectedIds.add(this.activeOperation.assistantMessageId);
    }
    const keepIds = new Set<string>();
    unique.forEach((message) => {
      if (protectedIds.has(message.id)) keepIds.add(message.id);
    });
    for (
      let index = unique.length - 1;
      index >= 0 && keepIds.size < this.maxMessagesPerSession;
      index -= 1
    ) {
      keepIds.add(unique[index].id);
    }
    return unique.filter((message) => keepIds.has(message.id));
  }

  private async finishOperation(
    operation: ActiveOperation,
    outcome: AgentRunOutcome,
  ): Promise<void> {
    if (!this.isCurrentOperation(operation)) return;
    if (operation.flushTimer) {
      clearTimeout(operation.flushTimer);
      operation.flushTimer = null;
    }
    if (operation.stopTimer) {
      clearTimeout(operation.stopTimer);
      operation.stopTimer = null;
    }
    const unconfirmed = operation.imageOutput === "unconfirmed"
      || (operation.imageOutput === "pending" && operation.lastSequence >= 0);
    if (unconfirmed) operation.pendingTokens = "";
    else this.flushTokens(operation);

    const snapshot = this.getSessionSnapshot(operation.sessionId);
    const delivery: ConversationDelivery = outcome.status === "completed"
      ? (unconfirmed ? "failed" : "complete")
      : outcome.status;
    let errorText: string | undefined;
    if (unconfirmed) errorText = clientErrorMessage("imageAnswerUnconfirmed");
    else if (delivery === "cancelled") errorText = clientErrorMessage("stopped");
    else if (delivery === "failed") errorText = outcome.error?.message ?? clientErrorMessage("generationFailed");
    const liveSteps = snapshot.run?.requestId === operation.requestId ? snapshot.run.steps : [];
    const steps = unconfirmed ? [] : settleActiveSteps(
      liveSteps, this.now(), delivery === "complete" ? "done" : "error", errorText,
    );
    const assistantMessageId = outcome.messageId || operation.assistantMessageId;
    this.activeOperation = null;
    this.updateSession(
      operation.sessionId,
      (current) => ({
        ...current,
        error: errorText ?? null,
        messages: this.boundMessages(
          operation.sessionId,
          updateMessage(current.messages, operation.assistantMessageId, (message) => ({
            ...(unconfirmed ? discardPreview(message) : message),
            id: assistantMessageId,
            persisted: Boolean(outcome.messageId),
            replyToId: operation.userMessageId,
            runId: outcome.messageId ? outcome.runId : undefined,
            delivery,
            errorMessage: errorText,
            steps: persistentSteps(steps),
          })).map((message) =>
            message.delivery === "pending"
              ? { ...message, delivery: "complete" as const }
              : message,
          ),
        ),
        run: current.run?.requestId === operation.requestId ? null : current.run,
      }),
      true,
    );
    this.notifyActivity();

    const threadId = this.getSessionSnapshot(operation.sessionId).threadId;
    if (threadId && unconfirmed) {
      await this.loadHistoryPage(operation.sessionId, null, "replace", operation.userMessageId);
    } else if (threadId && outcome.messageId) {
      await this.ensureHistory(operation.sessionId, { force: true });
    }
  }

  private async resolveApproval(
    sessionId: string,
    toolCallId: string,
    approved: boolean,
    reason = "",
  ): Promise<void> {
    this.assertAvailable();
    const operation = this.activeOperation;
    const snapshot = this.getSessionSnapshot(sessionId);
    const approval = snapshot.run?.pendingApproval;
    if (approval?.resolving) return;
    if (
      !operation ||
      operation.sessionId !== sessionId ||
      !snapshot.threadId ||
      !operation.runId ||
      !approval ||
      approval.toolCallId !== toolCallId
    ) {
      throw new Error(clientErrorMessage("approvalExpired"));
    }
    this.updateSession(sessionId, (current) =>
      current.run?.pendingApproval?.toolCallId === toolCallId
        ? {
            ...current,
            run: {
              ...current.run,
              pendingApproval: { ...current.run.pendingApproval, resolving: true },
            },
          }
        : current,
    );
    try {
      if (approved) {
        await this.transport.approveTool({
          agentId: this.agentId,
          threadId: snapshot.threadId,
          runId: operation.runId,
          toolCallId,
        });
      } else {
        await this.transport.rejectTool({
          agentId: this.agentId,
          threadId: snapshot.threadId,
          runId: operation.runId,
          toolCallId,
          reason,
        });
      }
      if (!this.isCurrentOperation(operation)) return;
      this.updateSession(sessionId, (current) =>
        current.run?.pendingApproval?.toolCallId === toolCallId
          ? { ...current, run: { ...current.run, pendingApproval: null } }
          : current,
      );
    } catch (failure) {
      if (this.isCurrentOperation(operation)) {
        this.updateSession(sessionId, (current) =>
          current.run?.pendingApproval?.toolCallId === toolCallId
            ? {
                ...current,
                error: errorMessage(failure, clientErrorMessage("approvalFailed")),
                run: {
                  ...current.run,
                  pendingApproval: { ...current.run.pendingApproval, resolving: false },
                },
              }
            : current,
        );
      }
      throw failure;
    }
  }

  private isCurrentOperation(operation: ActiveOperation): boolean {
    return !this.disposed && this.activeOperation === operation;
  }

  private isCurrentHistory(sessionId: string, requestId: number): boolean {
    return !this.disposed && this.historyOperations.get(sessionId)?.requestId === requestId;
  }

  private updateSession(
    sessionId: string,
    update: (snapshot: ConversationSessionSnapshot) => ConversationSessionSnapshot,
    refreshIndex = false,
  ): void {
    const record = this.record(sessionId);
    const next = update(record.snapshot);
    if (next === record.snapshot) return;
    // Both history pages and optimistic sends can fill the window. A stale
    // cursor skips evicted questions when retrying a reply that is still visible.
    record.snapshot = next.history.hasMore && next.messages.length >= this.maxMessagesPerSession
      ? { ...next, history: { ...next.history, hasMore: false, nextCursor: null } }
      : next;
    record.listeners.forEach((listener) => listener());
    if (refreshIndex) this.refreshIndex();
  }

  private refreshIndex(): void {
    const sessions = [...this.sessions.values()].map(({ snapshot }) => ({
      sessionId: snapshot.sessionId,
      threadId: snapshot.threadId,
      running: snapshot.run !== null,
      startedAt: snapshot.run?.startedAt ?? null,
    }));
    const next: ConversationIndexSnapshot = {
      activeSessionId: this.activeSessionId,
      activeRunSessionId: this.activeOperation?.sessionId ?? null,
      sessions,
    };
    const unchanged =
      next.activeSessionId === this.indexSnapshot.activeSessionId &&
      next.activeRunSessionId === this.indexSnapshot.activeRunSessionId &&
      next.sessions.length === this.indexSnapshot.sessions.length &&
      next.sessions.every((entry, index) => {
        const current = this.indexSnapshot.sessions[index];
        return (
          entry.sessionId === current.sessionId &&
          entry.threadId === current.threadId &&
          entry.running === current.running &&
          entry.startedAt === current.startedAt
        );
      });
    if (unchanged) return;
    this.indexSnapshot = next;
    this.indexListeners.forEach((listener) => listener());
  }

  private record(sessionId: string): SessionRecord {
    this.assertAvailable();
    const record = this.sessions.get(sessionId);
    if (!record) {
      throw new Error(clientErrorMessage("sessionMissing", { event: sessionId }));
    }
    return record;
  }

  private touch(sessionId: string): void {
    const record = this.sessions.get(sessionId);
    if (record) record.lastAccess = ++this.accessSerial;
  }

  private pruneSessions(): void {
    while (this.sessions.size > this.maxSessions) {
      const candidate = [...this.sessions.entries()]
        .filter(([sessionId, record]) => {
          const { snapshot } = record;
          return (
            sessionId !== this.activeSessionId &&
            sessionId !== this.activeOperation?.sessionId &&
            snapshot.run === null &&
            record.listeners.size === 0 &&
            !this.historyOperations.has(sessionId)
          );
        })
        .sort((left, right) => left[1].lastAccess - right[1].lastAccess)[0];
      if (!candidate) return;
      const [sessionId, record] = candidate;
      this.sessions.delete(sessionId);
      if (record.snapshot.threadId) this.sessionsByThread.delete(record.snapshot.threadId);
    }
  }

  private assertAvailable(): void {
    if (this.disposed) throw new ConversationDisposedError();
  }

  private notifyActivity(): void {
    try {
      const result = this.callbacks.onActivity?.();
      if (result && typeof result.then === "function") void result.catch(() => {});
    } catch {
      // Activity refresh is best effort and must not fail the conversation.
    }
  }
}
