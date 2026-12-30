/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api, ApiError } from "@/lib/api";
import { APP_INITIALIZATION_STORAGE_KEYS } from "@/lib/app-initialization";
import { clearToken, setToken } from "@/lib/auth";
import type { Capabilities } from "@/lib/types";
import messages from "@/messages/zh-CN.json";
import webPackage from "@/package.json";
import { AppShell, useApp } from "./app-shell";
import { useSearchWorkspace } from "./search/search-provider";
import { SourceCreateForm } from "./source-create-form";

const router = { push: vi.fn(), replace: vi.fn(), refresh: vi.fn() };
vi.mock("next/navigation", () => ({
  useRouter: () => router,
  usePathname: () => window.location.pathname,
}));
vi.mock("@/components/features/knowledge-universe", () => ({ KnowledgeUniverse: () => null }));
vi.mock("@/components/features/space-backdrop", () => ({ SpaceBackdrop: () => null }));
vi.mock("@/components/features/pet", () => ({ PetWithPreference: () => null }));
vi.mock("@/components/features/pet-mini-workspace", () => ({
  PetMiniWorkspace: function Panel({ panelView }: { panelView: string }) {
    const { workspaceSection } = useApp();
    return <output data-mini-panel={panelView === "workspace" ? workspaceSection : panelView} />;
  },
}));

let root: Root;
let container: HTMLDivElement;
const baseCapabilities: Capabilities = {
  llm_configured: true, llm_provider: "openai", llm_model: "model", embedding_model: "embed",
  vector_provider: "lancedb", language: "zh", search_strategy: "vector", document_parser: "auto",
  effective_document_parser: "markitdown", mineru_configured: false, max_upload_mb: 25, timezone: "Asia/Shanghai",
};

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
  vi.spyOn(api, "capabilities").mockResolvedValue(baseCapabilities);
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

async function visit(url: string, children?: React.ReactNode) {
  window.history.replaceState(null, "", url);
  await act(async () => root.render(
    <React.StrictMode>
      <NextIntlClientProvider locale="zh-CN" timeZone="Asia/Shanghai" messages={messages}>
        <AppShell><main>{children ?? window.location.pathname}</main></AppShell>
      </NextIntlClientProvider>
    </React.StrictMode>,
  ));
}

function button(label: string) {
  return container.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
}

it.each([96, 97, 101])("pages through %i threads and refreshes conversation activity", async (count) => {
  const rows = Array.from({ length: count }, (_, index) => ({
    id: String(index), agent_id: "agent", title: "Thread " + index,
    created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
  }));
  vi.mocked(api.listThreads).mockImplementation(async (_, { limit = 100, offset = 0 } = {}) => {
    if (limit > 100) throw new Error("Invalid page size");
    return rows.slice(offset, offset + limit);
  });
  let sidebar!: ReturnType<typeof useApp>;
  function ThreadProbe() {
    sidebar = useApp();
    return null;
  }
  await visit("/chat", <ThreadProbe />);
  for (let i = 0; sidebar.hasMoreThreads && i < 20; i++) {
    await act(async () => sidebar.loadMoreThreads());
  }
  expect(sidebar.hasMoreThreads).toBe(false);
  expect(sidebar.threads).toEqual(rows);
  if (count < 97) return;

  const [active] = rows.splice(96, 1);
  rows.unshift({ ...active, updated_at: "2026-01-03T00:00:00Z" });
  rows[2] = { ...rows[2], title: "Renamed" };
  await act(async () => sidebar.refreshThreads());
  expect(sidebar.threads).toEqual(rows);
  expect(sidebar.threads[0].id).toBe("96");
});

it("shows one knowledge base title and keeps it in the header when the sidebar collapses", async () => {
  await visit("/chat");
  const title = messages.Metadata.productName;
  const brand = container.querySelector('[data-sidebar="header"] a');
  expect(brand?.textContent).toBe(`${title}v${webPackage.version}`);
  expect(container.querySelector("header")?.textContent).not.toContain(title);
  await act(async () => button(messages.Sidebar.collapse)!.click());
  expect(container.querySelector('header a[href="/chat"]')?.textContent).toBe(title);
});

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

it("keeps the requested assistant panel open across mode changes and enters a plain canvas from the header", async () => {
  const { PetWithPreference } = await vi.importActual<typeof import("./pet")>("./pet");
  const panel = () => container.querySelector("[data-mini-panel]")?.getAttribute("data-mini-panel");
  await visit("/chat", <PetWithPreference />);
  const settings = container.querySelector<HTMLButtonElement>('[data-pet-toolbar] [data-slot="appearance"]');
  await act(async () => settings!.click());
  expect(panel()).toBe("assistant-settings");
  await act(async () => button(messages.AppShell.exitExplore)!.click());
  await act(async () => button(messages.SiteHeader.enterExploreAria)!.click());
  expect(panel()).toBeUndefined();
  await act(async () => button(messages.AppShell.exitExplore)!.click());
});

it.each(["explore-only", "hidden"])("respects %s assistant visibility for workspace shortcuts", async (presence) => {
  localStorage.setItem(APP_INITIALIZATION_STORAGE_KEYS.petPresence, presence);
  const { PetWithPreference } = await vi.importActual<typeof import("./pet")>("./pet");
  await visit("/chat", <PetWithPreference />);
  for (const [key, section] of [["k", "search"], ["j", "answer"]]) {
    const event = new KeyboardEvent("keydown", { key, ctrlKey: true, cancelable: true });
    await act(async () => {
      window.dispatchEvent(event);
    });
    const panel = container.querySelector("[data-mini-panel]");
    expect(event.defaultPrevented).toBe(presence !== "hidden");
    expect(panel?.getAttribute("data-mini-panel")).toBe(presence === "hidden" ? undefined : section);
  }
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

const missing = { reason: "vector_provider_lacks_lexical", message: "Missing index" };
const emptyOceanBase: Capabilities = {
  ...baseCapabilities, vector_provider: "oceanbase", search_strategy: "multi",
  search_strategies: ["vector"],
  search_strategies_disabled: { multi: missing, multi_es_fast: missing, multi_jev: missing },
};
const indexed: Capabilities = {
  ...emptyOceanBase, search_strategies: ["vector", "multi", "multi_es_fast", "multi_jev"],
  search_strategies_disabled: {},
};
const unconfigured: Capabilities = {
  ...indexed, search_strategies: ["vector", "multi", "multi_es_fast"],
  search_strategies_disabled: { multi_jev: { reason: "jev_not_configured", message: "Configure JEV" } },
};

function SourceAndSearch() {
  const { capabilities, refreshCapabilities } = useApp();
  const { strategy, setStrategy } = useSearchWorkspace();
  return <>
    <SourceCreateForm onCreated={() => {}} />
    <button onClick={refreshCapabilities} aria-label="reload" />
    <button onClick={() => setStrategy("vector")} aria-label="choose vector" />
    <output>{strategy}/{capabilities?.search_strategies_disabled?.multi_jev?.reason ?? "enabled"}</output>
  </>;
}

async function openLibrary(initial: Capabilities) {
  vi.spyOn(api, "createSource").mockResolvedValue({
    id: "source", name: "Test", description: "", source_type: "document", connector_kind: "file_upload",
    status: "active", document_count: 0, chunk_count: 0, event_count: 0, created_at: "", updated_at: "",
  });
  vi.mocked(api.capabilities).mockResolvedValue(initial);
  await visit("/knowledge", <SourceAndSearch />);
  return vi.mocked(api.capabilities).mockClear();
}

async function submitSource() {
  const input = container.querySelector<HTMLInputElement>("form input")!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value")!.set!.call(input, "Test");
    input.dispatchEvent(new Event("input", { bubbles: true }));
  });
  await act(async () => container.querySelector<HTMLButtonElement>('form button[type="submit"]')!.click());
}

it("checks OceanBase after provisioning and restores the saved mode only when the server enables it", async () => {
  const read = await openLibrary(emptyOceanBase);
  const pending = Promise.withResolvers<Capabilities>();
  read.mockReturnValueOnce(pending.promise);
  const status = () => container.querySelector("output")?.textContent;
  expect(status()).toBe("vector/vector_provider_lacks_lexical");
  await submitSource();
  await submitSource();
  expect(read).toHaveBeenCalledTimes(1);
  expect(status()).toBe("vector/vector_provider_lacks_lexical");
  await act(async () => pending.resolve(unconfigured));
  expect(status()).toBe("multi/jev_not_configured");
  await submitSource();
  expect(read).toHaveBeenCalledTimes(1);
});

it.each([baseCapabilities, { ...emptyOceanBase, vector_provider: "pgvector" }, { ...baseCapabilities, vector_provider: "oceanbase" }])(
  "skips extra reads for static or legacy $vector_provider reports", async initial => {
    const read = await openLibrary(initial);
    await submitSource();
    expect(read).not.toHaveBeenCalled();
  },
);

it("keeps the last report on failure and retries only after another write", async () => {
  const read = await openLibrary({ ...emptyOceanBase, search_strategy: "vector" });
  read.mockRejectedValueOnce(new Error("offline")).mockResolvedValue(indexed);
  await submitSource();
  await visit("/search", <SourceAndSearch />);
  await visit("/settings?tab=knowledge", <SourceAndSearch />);
  expect(read).toHaveBeenCalledTimes(1);
  expect(container.querySelector("output")?.textContent).toBe("vector/vector_provider_lacks_lexical");
  await submitSource();
  expect(container.querySelector("output")?.textContent).toBe("vector/enabled");
});

it("rechecks once when writes overtake a negative report", async () => {
  const read = await openLibrary(emptyOceanBase);
  const pending = Promise.withResolvers<Capabilities>();
  read.mockReturnValueOnce(pending.promise).mockResolvedValue(indexed);
  await submitSource();
  await submitSource();
  await submitSource();
  expect(read).toHaveBeenCalledTimes(1);
  await act(async () => pending.resolve(emptyOceanBase));
  expect(read).toHaveBeenCalledTimes(2);
  expect(container.querySelector("output")?.textContent).toBe("multi/enabled");
});

it("does not replace a newer saved strategy with a late provisioning response", async () => {
  const read = await openLibrary(emptyOceanBase);
  const pending = Promise.withResolvers<Capabilities>();
  read.mockReturnValueOnce(pending.promise).mockResolvedValue({ ...unconfigured, search_strategy: "vector" });
  await submitSource();
  await act(async () => button("reload")!.click());
  await act(async () => pending.resolve(indexed));
  expect(container.querySelector("output")?.textContent).toBe("vector/jev_not_configured");
});

it("leaves an explicit vector selection in place when the saved expansion mode becomes available", async () => {
  const read = await openLibrary(emptyOceanBase);
  read.mockResolvedValue(indexed);
  await act(async () => button("choose vector")!.click());
  await submitSource();
  expect(container.querySelector("output")?.textContent).toBe("vector/enabled");
});
