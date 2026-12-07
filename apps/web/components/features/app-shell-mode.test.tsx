/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api, ApiError } from "@/lib/api";
import { APP_INITIALIZATION_STORAGE_KEYS } from "@/lib/app-initialization";
import { clearToken, setToken } from "@/lib/auth";
import messages from "@/messages/zh-CN.json";
import { AppShell } from "./app-shell";

const router = { push: vi.fn(), replace: vi.fn(), refresh: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => window.location.pathname,
}));
vi.mock("@/components/features/knowledge-universe", () => ({ KnowledgeUniverse: () => null }));
vi.mock("@/components/features/space-backdrop", () => ({ SpaceBackdrop: () => null }));
vi.mock("@/components/features/pet", () => ({ PetWithPreference: () => null }));

let root: Root;
let container: HTMLDivElement;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  vi.stubGlobal("matchMedia", () => ({
    matches: false, addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(),
  }));
  setToken("test-session");
  const timestamp = "2026-01-01T00:00:00Z";
  vi.spyOn(api, "me").mockResolvedValue({ id: "user", name: "User", email: "user@example.test", created_at: timestamp });
  vi.spyOn(api, "getDefaultAgent").mockResolvedValue({ id: "agent", name: "Agent", avatar: "AI", persona: {}, created_at: timestamp, updated_at: timestamp });
  vi.spyOn(api, "capabilities").mockResolvedValue({
    llm_configured: true, llm_provider: "openai", llm_model: "model", embedding_model: "embed",
    vector_provider: "lancedb", language: "zh", search_strategy: "vector", document_parser: "auto",
    effective_document_parser: "markitdown", mineru_configured: false, max_upload_mb: 25, timezone: "Asia/Shanghai",
  });
  vi.spyOn(api, "modelSetupStatus").mockResolvedValue({ required: false, environment_configured: true, database_configured: false });
  vi.spyOn(api, "listThreads").mockResolvedValue([]);
  container = document.createElement("div");
  document.body.append(container);
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  clearToken();
  localStorage.clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function visit(url: string) {
  window.history.replaceState(null, "", url);
  await act(async () => root.render(
    <React.StrictMode>
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <AppShell><main>{window.location.pathname}</main></AppShell>
      </NextIntlClientProvider>
    </React.StrictMode>,
  ));
}

function button(label: string) {
  return container.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
}

it.each(["missing", "rejected"])("loads a fresh login document after a %s session at startup", async (session) => {
  if (session === "missing") clearToken();
  else vi.mocked(api.me).mockRejectedValue(new ApiError(401, "expired", "Session expired"));

  const destination = "/settings?tab=integrations#devices";
  const location = Object.assign(new URL(destination, window.location.origin), { replace: vi.fn() });
  vi.stubGlobal("window", new Proxy(window, {
    get: (target, key) => key === "location" ? location : Reflect.get(target, key, target),
  }));
  await visit(destination);
  expect(location.replace).toHaveBeenCalled();
  const login = new URL(location.replace.mock.lastCall?.[0], location.origin);
  expect(login.pathname).toBe("/login");
  expect(login.searchParams.get("next")).toBe(destination);
});

it("opens a settings deep link normally but lets the user enter and exit explore there", async () => {
  localStorage.setItem(APP_INITIALIZATION_STORAGE_KEYS.appMode, "explore");
  await visit("/settings?tab=integrations");
  expect(container.querySelector("main")?.closest('[aria-hidden="true"]')).toBeNull();
  expect(localStorage.getItem(APP_INITIALIZATION_STORAGE_KEYS.appMode)).toBe("normal");

  await act(async () => button(messages.SiteHeader.enterExploreAria)!.click());
  expect(button(messages.AppShell.exitExplore)).not.toBeNull();
  expect(localStorage.getItem(APP_INITIALIZATION_STORAGE_KEYS.appMode)).toBe("explore");

  await act(async () => button(messages.AppShell.exitExplore)!.click());
  expect(button(messages.AppShell.exitExplore)).toBeNull();
  expect(container.querySelector("main")?.closest('[aria-hidden="true"]')).toBeNull();
  expect(window.location.search).toBe("?tab=integrations");
});

it("reveals settings on navigation from an exploring workspace", async () => {
  localStorage.setItem(APP_INITIALIZATION_STORAGE_KEYS.appMode, "explore");
  await visit("/knowledge");
  expect(button(messages.AppShell.exitExplore)).not.toBeNull();

  await visit("/settings?tab=model");
  expect(button(messages.AppShell.exitExplore)).toBeNull();
  expect(container.querySelector("main")?.closest('[aria-hidden="true"]')).toBeNull();
  expect(localStorage.getItem(APP_INITIALIZATION_STORAGE_KEYS.appMode)).toBe("normal");
});
