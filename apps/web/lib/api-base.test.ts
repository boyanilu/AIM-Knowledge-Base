// @vitest-environment jsdom
import { afterEach, expect, test, vi } from "vitest";
import { matchesEdition, resolveApiBase } from "./api-base";

afterEach(() => { vi.unstubAllEnvs(); vi.unstubAllGlobals(); vi.restoreAllMocks(); delete window.sagDesktop; });

test("web editions never fall back to the current host or the desktop API", () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "a");
  vi.stubGlobal("window", {
    location: { protocol: "http:", hostname: "192.168.1.9" },
    sagDesktop: { isDesktop: true, apiBase: "http://127.0.0.1:8000" },
  });
  expect(resolveApiBase("http://127.0.0.1:8101")).toBe("http://127.0.0.1:8101");
  expect(() => resolveApiBase()).toThrow("explicit API address");
});

test("desktop editions use only the local port from preload", () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
  vi.stubEnv("NEXT_PUBLIC_AIM_DESKTOP_BUILD", "1");
  const sagDesktop = { isDesktop: true, apiBase: "http://127.0.0.1:43210" };
  vi.stubGlobal("window", { sagDesktop });
  expect(resolveApiBase("http://localhost:8000")).toBe(sagDesktop.apiBase);
  for (const address of ["", "https://api.example", "http://127.0.0.1:65536", "http://127.0.0.1:43210/path"]) {
    sagDesktop.apiBase = address;
    expect(() => resolveApiBase("http://localhost:8000")).toThrow("desktop API address");
  }
});

test("a stale page must recheck the server before sending a name, password or registration", async () => {
  const base = "http://127.0.0.1:8963";
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "a");
  vi.stubEnv("NEXT_PUBLIC_API_BASE", base);
  vi.resetModules();
  const { api } = await import("./api");
  const fetcher = vi.spyOn(globalThis, "fetch").mockImplementation(async () =>
    Response.json({ status: "ok", edition: "b", features: ["pcd"] }));
  const user = { name: "Preview", email: "preview@example.test", password: "synthetic" };
  for (const submit of [() => api.login({ name: user.name }), () => api.login(user), () => api.register(user)]) {
    await expect(submit()).rejects.toMatchObject({ status: 409, code: "edition_mismatch" });
    expect(fetcher).toHaveBeenCalledExactlyOnceWith(`${base}/api/v1/system/health`, {
      credentials: "omit", redirect: "error", cache: "no-store", signal: expect.anything(),
    });
    fetcher.mockClear();
  }
  fetcher.mockResolvedValueOnce(Response.json({ status: "ok", edition: "a", features: [] }))
    .mockResolvedValueOnce(Response.json({ user: { name: user.name } }));
  await api.login({ name: user.name });
  expect(fetcher).toHaveBeenCalledTimes(2);
  const [url, options] = fetcher.mock.calls[1];
  expect(url).toBe(`${base}/api/v1/auth/login`);
  expect(new Headers(options?.headers).get("X-AIM-Edition")).toBe("a");
  expect(options?.redirect).toBe("error");
});

test("edition health checks are anonymous and reject mismatches, older services and network errors", async () => {
  const fetcher = vi.spyOn(globalThis, "fetch")
    .mockResolvedValueOnce(Response.json({ status: "ok", edition: "a", features: [] }))
    .mockResolvedValueOnce(Response.json({ status: "ok", edition: "a", features: ["pcd"] }))
    .mockResolvedValueOnce(Response.json({ status: "ok", edition: "a" }))
    .mockResolvedValueOnce(Response.json({ status: "ok", edition: "b", features: [] }))
    .mockResolvedValueOnce(Response.json({ status: "ok" }))
    .mockRejectedValueOnce(new Error("offline"));
  const check = () => matchesEdition("http://127.0.0.1:8101", "a");
  expect(await check()).toBe(true);
  expect(fetcher).toHaveBeenCalledWith("http://127.0.0.1:8101/api/v1/system/health", {
    credentials: "omit", redirect: "error", cache: "no-store", signal: expect.anything(),
  });
  for (let i = 0; i < 5; i++) expect(await check()).toBe(false);
});

test("Desktop requests follow the selected runtime API port instead of the build-time port", () => {
  Object.defineProperty(window, "sagDesktop", { configurable: true, value: {
    isDesktop: true, apiBase: "http://127.0.0.1:49152",
  } });
  expect(resolveApiBase("http://localhost:8000")).toBe("http://127.0.0.1:49152");
});

test("ordinary Web and older Desktop builds retain their configured address", () => {
  expect(resolveApiBase("https://api.example")).toBe("https://api.example");
  Object.defineProperty(window, "sagDesktop", { configurable: true, value: { isDesktop: true } });
  expect(resolveApiBase("http://localhost:8000")).toBe("http://localhost:8000");
});

test("LAN Web keeps the existing same-host API fallback", () => {
  vi.stubGlobal("window", { location: { protocol: "http:", hostname: "192.168.1.9" } });
  expect(resolveApiBase("http://localhost:8000")).toBe("http://192.168.1.9:8000");
  expect(resolveApiBase("https://api.example/prefix")).toBe("https://api.example/prefix");
});

test("server rendering retains the configured API without a Desktop bridge", () => {
  vi.stubGlobal("window", undefined);
  expect(resolveApiBase("https://api.example")).toBe("https://api.example");
});

// Exercise the real API client so extracting the resolver cannot leave it unwired.
test("the API client sends requests to the Desktop runtime address", async () => {
  Object.defineProperty(window, "sagDesktop", { configurable: true, value: {
    isDesktop: true, apiBase: "http://127.0.0.1:49153",
  } });
  const fetcher = vi.spyOn(globalThis, "fetch").mockResolvedValue(new Response(JSON.stringify({ auth_mode: "local" }), { status: 200 }));
  vi.resetModules();
  const { api } = await import("./api");
  await api.authStatus();
  expect(fetcher.mock.calls[0][0]).toBe("http://127.0.0.1:49153/api/v1/auth/status");
});
