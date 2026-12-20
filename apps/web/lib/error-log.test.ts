/** @vitest-environment jsdom */
import { afterEach, expect, it, vi } from "vitest";

import { DiagnosticsStore } from "./diagnostics";
import { captureException, listenForErrors, loadErrors, reportError } from "./error-log";

const getToken = vi.hoisted(() => vi.fn(() => "test-token"));
vi.mock("./auth", () => ({ getToken }));

afterEach(() => {
  localStorage.clear();
  getToken.mockReset();
  vi.unstubAllGlobals();
});

it("reports only safe runtime metadata and releases both listeners", () => {
  const fetch = vi.fn().mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetch);
  const stop = listenForErrors();
  const error = new TypeError("private-content");
  error.stack = "private-content\n    at render (https://example.test/private/path/main.js:48:3)";
  window.dispatchEvent(new ErrorEvent("error", { error }));
  captureException("react", error);
  const rejection = Object.assign(new Event("unhandledrejection"), { reason: "private-content" });
  window.dispatchEvent(rejection);
  stop();
  window.dispatchEvent(rejection);
  expect(fetch).toHaveBeenCalledTimes(2);
  const [path, request] = fetch.mock.calls[0];
  expect(path).toMatch(/\/api\/v1\/system\/errors$/);
  expect(request.headers.Authorization).toBe("Bearer test-token");
  expect(JSON.parse(request.body)).toEqual({
    operation: "window", code: "javascript_error", exception: "TypeError", location: "main.js:48:3",
  });
  expect(JSON.parse(fetch.mock.calls[1][1].body)).toEqual({
    operation: "promise", code: "unhandled_rejection", exception: "Error",
  });
});

it("separates offline records by account without storing a credential", async () => {
  const token = (sub: string) => `header.${btoa(JSON.stringify({ sub }))}.private-signature`;
  const fetch = vi.fn().mockResolvedValue({ ok: false });
  vi.stubGlobal("fetch", fetch);
  getToken.mockReturnValue(token("a".repeat(32)));
  await reportError({ operation: "sse", code: "stream_interrupted" }, "stream-id");
  expect(fetch.mock.calls[0][1].headers["X-Request-Id"]).toBe("stream-id");
  expect((await loadErrors()).entries[0].request_id).toBe("stream-id");
  expect(JSON.stringify(localStorage)).not.toContain("private-signature");
  getToken.mockReturnValue(token("b".repeat(32)));
  expect((await loadErrors()).entries).toEqual([]);
});

it("keeps bounded local history without reporting cancellations, normal activity or HTTP errors twice", async () => {
  const fetch = vi.fn().mockRejectedValue(new Error("offline"));
  vi.stubGlobal("fetch", fetch);
  const store = new DiagnosticsStore();
  store.record("qa.ask", { query: "private" });
  store.record("qa.error", { run_id: "r", status: "cancelled" });
  store.record("error", { source: "api", error_code: "aborted" });
  store.record("error", { source: "api", status: 502, request_id: "recorded" });
  for (let i = 0; i < 51; i++) store.record("error", { source: "api", error_code: "network", path: "/private" });
  expect(fetch).not.toHaveBeenCalled();
  await reportError({ operation: "search", code: "timeout" });
  expect(fetch).toHaveBeenCalledTimes(1);
  store.clear();
  const history = await loadErrors();
  expect(history.offline).toBe(true);
  expect(history.entries).toHaveLength(50);
  expect(history.entries[0]).toMatchObject({ source: "web", code: "timeout" });
  expect(JSON.stringify(history)).not.toContain("private");
  expect(fetch).toHaveBeenCalledTimes(2);
});
