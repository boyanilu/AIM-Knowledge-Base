import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentStreamProtocolError, streamAgentAsk } from "./sse";

function terminalResponse(type = "run.completed", payload = {}): Response {
  const event = {
    version: 1,
    type,
    run_id: "run-1",
    sequence: 1,
    timestamp: "2026-07-13T00:00:00Z",
    turn: 1,
    payload,
  };
  return new Response(`event: ${type}\ndata: ${JSON.stringify(event)}\n\n`, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("agent ask transport", () => {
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
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: true, body: { getReader: () => ({ read }) } }));
    await expect(streamAgentAsk("agent", "thread", { query: "q", web_enabled: false }, vi.fn()))
      .resolves.toMatchObject({ status: "cancelled", messageId: "saved" });
  });

  it("still rejects a stream that ends before any terminal frame", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(terminalResponse("message.delta", { delta: "draft" })));
    await expect(streamAgentAsk("agent", "thread", { query: "q", web_enabled: false }, vi.fn()))
      .rejects.toBeInstanceOf(AgentStreamProtocolError);
  });

  it.each(["failed", "cancelled"])("retains the persisted message ID for %s runs", async (status) => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(
      terminalResponse(`run.${status}`, { message_id: "saved-answer" }),
    ));
    await expect(streamAgentAsk("agent-1", "thread-1", { query: "图", web_enabled: false }, vi.fn()))
      .resolves.toMatchObject({ status, messageId: "saved-answer" });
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
