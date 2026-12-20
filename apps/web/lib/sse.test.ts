/** @vitest-environment jsdom */
import { afterEach, describe, expect, it, vi } from "vitest";

import { clearToken, setToken } from "./auth";
import { captureException } from "./error-log";
import { streamAgentAsk } from "./sse";

function completedResponse(): Response {
  const event = {
    version: 1,
    type: "run.completed",
    run_id: "run-1",
    sequence: 1,
    timestamp: "2026-07-13T00:00:00Z",
    turn: 1,
    payload: {},
  };
  return new Response(`event: run.completed\ndata: ${JSON.stringify(event)}\n\n`, {
    status: 200,
    headers: { "Content-Type": "text/event-stream" },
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
    let response = completedResponse();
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
    expect(JSON.parse(report.body)).toEqual({ operation: "sse", code });
  });

  it.each([false, true])("sends web_enabled=%s on every round", async (webEnabled) => {
    const fetchMock = vi.fn().mockResolvedValue(completedResponse());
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
