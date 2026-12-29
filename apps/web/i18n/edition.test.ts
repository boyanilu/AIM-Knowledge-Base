import { afterEach, expect, it, vi } from "vitest";

import en from "@/messages/en-US.json";
import zh from "@/messages/zh-CN.json";

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.resetModules();
});

it("keeps legacy names in both languages when no edition is selected", async () => {
  const { editionMessages } = await import("./edition");
  for (const catalog of [en, zh]) {
    const messages = editionMessages(catalog);
    expect(messages.Metadata).toEqual(catalog.Metadata);
    expect(messages.Login).toEqual(catalog.Login);
    expect(messages.AppSidebar).toEqual(catalog.AppSidebar);
  }
});

it("separates persistent task names and pending questions even if a port is reused", async () => {
  async function readKeys(edition: string) {
    vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", edition);
    vi.resetModules();
    return [
      (await import("@/lib/octx-export-tasks")).OCTX_EXPORT_TASKS_STORAGE_KEY,
      (await import("@/lib/octx-import-tasks")).OCTX_IMPORT_TASKS_STORAGE_KEY,
      (await import("@/lib/pet-events")).PET_DRAFT_KEY,
    ];
  }
  const legacy = await readKeys("");
  expect(legacy).toEqual(["sag:octx-export-tasks:v1", "sag:octx-import-tasks:v1", "sag:pet-draft"]);
  expect(new Set([...legacy, ...await readKeys("a"), ...await readKeys("b")]).size).toBe(9);
});

it("applies a selected profile to both languages and rejects unexpected features", async () => {
  const base = "http://127.0.0.1:9102";
  vi.stubEnv("NEXT_PUBLIC_API_BASE", base);
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
  vi.stubEnv("NEXT_PUBLIC_AIM_PRODUCT", "Manufacturing");
  vi.stubEnv("NEXT_PUBLIC_AIM_AGENT", "Drilling");
  vi.stubEnv("NEXT_PUBLIC_AIM_SLOGAN", "Search instructions");
  const { editionMessages } = await import("./edition");
  const { DEFAULT_AGENT_NAME } = await import("@/lib/branding");
  for (const catalog of [en, zh]) {
    const messages = editionMessages(catalog);
    expect(messages.Metadata.productName).toBe("Manufacturing");
    expect(messages.Login.hero).toBe("Search instructions");
    expect(messages.AppSidebar.brandTagline).toBe("Drilling");
    expect(DEFAULT_AGENT_NAME).toBe("Drilling");
    expect(messages.Login.submit).toBe(catalog.Login.submit);
  }
  const { matchesEdition } = await import("@/lib/api-base");
  const fetcher = vi.spyOn(globalThis, "fetch");
  for (const [features, expected] of [[[], true], [["unknown"], false], [null, false], ["", false]] as const) {
    fetcher.mockResolvedValueOnce(Response.json({ status: "ok", edition: "b", features }));
    expect(await matchesEdition(base, "b")).toBe(expected);
  }
});
