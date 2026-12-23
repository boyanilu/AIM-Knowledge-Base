/** @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from "vitest";

import { clearToken, setToken } from "./auth";
import { captureException } from "./error-log";
import { AgentStreamProtocolError, streamAgentAsk } from "./sse";

const runId = "0123456789abcdef0123456789abcdef";

function terminalResponse(type = "run.completed", payload = {}): Response {
  const event = {
    version: 1,
    type,
    run_id: runId,
    sequence: 1,
    timestamp: "2026-07-13T00:00:00Z",
    turn: 1,
    payload,
  };
  return new Response(`event: ${type}\ndata: ${JSON.stringify(event)}\n\n`, {
    status: 200,
    headers: { "Content-Type": "text/event-stream", "X-Request-Id": "stream-id" },
  });
}

afterEach(() => {
  clearToken();
  vi.unstubAllGlobals();
});

describe("agent ask transport", () => {
  it.each([
    ["reader", "stream_interrupted"],
    ["frame", "invalid_response"],
    ["callback", "javascript_error"],
  ])("reports a %s failure once, even if it reaches the global listener", async (stage, code) => {
    setToken("test-token");
    const failure = new TypeError("private");
    let response = terminalResponse();
    if (stage === "reader") response = new Response(new ReadableStream({ start(c) { c.error(failure); } }));
    if (stage === "frame") response = new Response("data: invalid\n\n");
    response.headers.set("X-Request-Id", "stream-id");
    const fetch = vi.fn().mockResolvedValueOnce(response).mockResolvedValue({ ok: true });
    vi.stubGlobal("fetch", fetch);
    const error = await streamAgentAsk("agent", "thread", { query: "test", web_enabled: false }, () => {
      throw failure;
    }).catch((reason) => reason);
    if (stage !== "frame") expect(error).toBe(failure);
    captureException("promise", error);
    expect(fetch).toHaveBeenCalledTimes(2);
    const [, report] = fetch.mock.calls[1];
    expect(report.headers["X-Request-Id"]).toBe("stream-id");
    expect(JSON.parse(report.body)).toEqual({
      operation: "sse", code, ...(stage === "callback" && { run_id: runId }),
    });
  });

  it.each(["completed", "failed", "cancelled"])("links a persisted %s answer to the request and run", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(terminalResponse(`run.${status}`, { message_id: "answer" })));
    const result = await streamAgentAsk("agent", "thread", { query: "test", web_enabled: false }, vi.fn());
    expect(result).toMatchObject({ status, runId, requestId: "stream-id", messageId: "answer" });
  });

  it("sends only explicitly selected history attachments with the current source scope", async () => {
    const fetchMock = vi.fn().mockResolvedValue(terminalResponse());
    vi.stubGlobal("fetch", fetchMock);
    const body = {
      query: "compare", web_enabled: false, attachments: ["b", "a"],
      history_message_id: "user-original", source_ids: ["new-scope"],
    };
    await streamAgentAsk("agent", "thread", body, vi.fn());
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual(body);
  });

  it("keeps a complete terminal frame when the next socket read fails", async () => {
    const frame = await terminalResponse("run.cancelled", {
      message_id: "saved", partial_output: "", citations: [],
    }).arrayBuffer();
    const read = vi.fn().mockResolvedValueOnce({ done: false, value: new Uint8Array(frame) })
      .mockRejectedValueOnce(new Error("offline"));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({
      ok: true, headers: new Headers(), body: { getReader: () => ({ read }) },
    }));
    await expect(streamAgentAsk("agent", "thread", { query: "q", web_enabled: false }, vi.fn()))
      .resolves.toMatchObject({ status: "cancelled", messageId: "saved" });
  });

  it("still rejects a stream that ends before any terminal frame", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(terminalResponse("message.delta", { delta: "draft" })));
    await expect(streamAgentAsk("agent", "thread", { query: "q", web_enabled: false }, vi.fn()))
      .rejects.toBeInstanceOf(AgentStreamProtocolError);
  });

  it.each([false, true])("sends web_enabled=%s on every round", async (webEnabled) => {
    const fetchMock = vi.fn().mockResolvedValue(terminalResponse());
    vi.stubGlobal("fetch", fetchMock);

    await streamAgentAsk(
      "agent-1",
      "thread-1",
      { query: "测试", web_enabled: webEnabled },
      vi.fn(),
    );

    const request = fetchMock.mock.calls[0]?.[1] as RequestInit;
    expect(JSON.parse(String(request.body))).toMatchObject({
      query: "测试",
      web_enabled: webEnabled,
    });
  });
});
