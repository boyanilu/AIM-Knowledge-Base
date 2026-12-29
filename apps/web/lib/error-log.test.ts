/** @vitest-environment jsdom */
import { afterEach, expect, it, vi } from "vitest";

import { DiagnosticsStore } from "./diagnostics";
import { matchesEdition } from "./api-base";
import { captureException, listenForErrors, loadErrors, reportError } from "./error-log";

const getToken = vi.hoisted(() => vi.fn((): string | null => "test-token"));
vi.mock("./auth", () => ({ getToken }));
const token = (sub: string) => `header.${btoa(JSON.stringify({ sub }))}.private-signature`;

afterEach(() => {
  localStorage.clear();
  getToken.mockReset();
  vi.useRealTimers();
  vi.unstubAllGlobals();
  vi.unstubAllEnvs();
});

it("holds authenticated diagnostics locally until the expected edition has been verified", async () => {
  const base = "http://127.0.0.1:8963";
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "a");
  vi.stubEnv("NEXT_PUBLIC_API_BASE", base);
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({ status: "ok", edition: "a", features: [] }))
    .mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetch);
  getToken.mockReturnValue(token("a".repeat(32)));
  await reportError({ operation: "window", code: "javascript_error" });
  expect((await loadErrors()).entries).toHaveLength(1);
  expect(fetch).not.toHaveBeenCalled();
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
  expect((await loadErrors()).entries).toHaveLength(0);
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "a");
  expect(await matchesEdition(base, "a")).toBe(true);
  await reportError({ operation: "window", code: "javascript_error" });
  expect(fetch.mock.calls[1][0]).toBe(`${base}/api/v1/system/errors`);
});

it("reports only safe runtime metadata and releases both listeners", () => {
  const fetch = vi.fn().mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetch);
  const stop = listenForErrors();
  const error = new TypeError("private-content");
  error.stack = "TypeError: private\n/private.js:1:2\n    at native\n    at render (https://example.test/private/path/main.js:48:3)";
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

it("keeps the first Firefox and WebKit frame without its URL", () => {
  const fetch = vi.fn().mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetch);
  const error = new Error();
  error.stack = "inner@https://example.test/private/first.js:2:3\nouter@https://example.test/second.js:4:5";
  captureException("window", error);
  expect(JSON.parse(fetch.mock.calls[0][1].body).location).toBe("first.js:2:3");
});

it("separates offline records by account without storing a credential", async () => {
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

it("never reads or writes a shared browser log when the account is unknown", async () => {
  const old = JSON.stringify([{ ts: "2026-01-01", source: "web", operation: "api", code: "old" }]);
  localStorage.setItem("sag.error-log.v1", old);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue({ ok: false }));
  getToken.mockReturnValue(null);
  await reportError({ operation: "api", code: "network" });
  expect((await loadErrors()).entries).toMatchObject([{ code: "network" }]);
  for (const value of ["bad-token", token("invalid")]) {
    getToken.mockReturnValue(value);
    await reportError({ operation: "api", code: "network" });
    expect((await loadErrors()).entries).toEqual([]);
  }
  expect(localStorage.getItem("sag.error-log.v1")).toBe(old);
  getToken.mockReturnValue(token("a".repeat(32)));
  expect((await loadErrors()).entries).toEqual([]);
});

it("ignores malformed history and invalid optional fields without losing valid entries", async () => {
  const entry = { ts: "2026-01-01", source: "api", operation: "GET /test", code: "failed" };
  const invalid = [{ trace: false }, { status: "500" }, { exception: {} }, { stage: [] }, { count: -1 }];
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json({ entries: [] }))
    .mockResolvedValueOnce(Response.json([null, ...invalid.map((fields) => ({ ...entry, ...fields })), entry])));
  expect(await loadErrors()).toEqual({ entries: [], offline: true });
  expect(await loadErrors()).toEqual({ entries: [entry], offline: false });
});

it("keeps bounded local history without reporting cancellations, normal activity or HTTP errors twice", async () => {
  getToken.mockReturnValue(token("a".repeat(32)));
  const fetch = vi.fn().mockRejectedValue(new Error("offline"));
  vi.stubGlobal("fetch", fetch);
  const store = new DiagnosticsStore();
  store.record("qa.ask", { query: "private" });
  store.record("qa.error", { run_id: "r", status: "cancelled" });
  store.record("error", { source: "api", error_code: "aborted" });
  store.record("error", { source: "api", status: 502, request_id: "recorded" });
  expect(fetch).not.toHaveBeenCalled();
  await reportError({ operation: "search", code: "timeout" });
  for (let i = 0; i < 51; i++) store.record("error", { source: "api", error_code: "network", path: "/private" });
  expect(fetch).toHaveBeenCalledTimes(1);
  store.clear();
  const history = await loadErrors();
  expect(history.offline).toBe(true);
  expect(history.entries).toMatchObject([
    { source: "web", code: "network", count: 51 },
    { source: "web", code: "timeout" },
  ]);
  expect(JSON.stringify(history)).not.toContain("private");
  expect(fetch).toHaveBeenCalledTimes(2);
  vi.setSystemTime(Date.parse(history.entries[0].ts) + 30_000);
  await reportError({ operation: "api", code: "network" });
  expect((await loadErrors()).entries).toHaveLength(3);
  for (let i = 0; i < 51; i++) await reportError({ operation: "api", code: "network" }, String(i));
  const { entries } = await loadErrors();
  expect(entries).toHaveLength(50);
  expect(entries[0].request_id).toBe("50");
});
