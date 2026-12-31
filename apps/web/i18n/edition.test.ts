import { afterEach, expect, it, vi } from "vitest";

import en from "@/messages/en-US.json";
import zh from "@/messages/zh-CN.json";

const pcdNamespaces = ["Pcd", "PcdDemo", "PcdProcess", "PcdGenerate", "PcdInspection"] as const;

afterEach(() => {
  vi.restoreAllMocks();
  vi.unstubAllEnvs();
  vi.resetModules();
});

it("keeps legacy names and removes disabled tool copy in both languages", async () => {
  const { editionMessages } = await import("./edition");
  for (const catalog of [en, zh]) {
    const messages = editionMessages(catalog);
    expect(messages.Metadata).toEqual(catalog.Metadata);
    expect(messages.Login).toEqual(catalog.Login);
    for (const key of pcdNamespaces) expect(messages[key]).toEqual({});
    expect(messages.AgentActivity.tools.searchPcd).toBe("");
    expect(catalog.Pcd.title).toContain("PCD");
  }
});

it.each(["a", "b"])("omits scoring options, messages and stale disabled reasons in %s", async id => {
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", id);
  vi.stubEnv("NEXT_PUBLIC_AIM_JEV", "0");
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", id === "b" ? "1" : "0");
  const { editionMessages } = await import("./edition");
  const retrieval = await import("@/lib/retrieval-config");
  vi.stubEnv("NEXT_PUBLIC_API_BASE", "http://127.0.0.1:9100");
  const fetcher = vi.spyOn(globalThis, "fetch");
  await expect((await import("@/lib/api")).testJevModelConfig({})).rejects.toThrow("unavailable");
  expect(fetcher).not.toHaveBeenCalled();
  for (const catalog of [en, zh]) {
    expect(JSON.stringify(editionMessages(catalog))).not.toMatch(/jev|typesafe/i);
    expect(catalog.KnowledgeConfig.jevTitle).toContain("JEV");
  }
  expect(retrieval.SEARCH_STRATEGIES.map(entry => entry.value)).toEqual(["vector", "multi_es_fast", "multi"]);
  expect(retrieval.getEffectiveSearchStrategy("multi_jev")).toBe("vector");
  const translate = vi.fn();
  const stale = { reason: "jev_not_configured", message: "JEV" };
  expect(retrieval.getSearchStrategiesDisabled({ search_strategies_disabled: { multi_jev: stale } }, translate)).toEqual({});
  expect(retrieval.getSearchStrategiesDisabled(undefined, translate)).toEqual({});
  expect(translate).not.toHaveBeenCalled();
});

it("accepts the default edition only when the API advertises its scoring feature", async () => {
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "default");
  vi.stubEnv("NEXT_PUBLIC_AIM_JEV", "1");
  const { matchesEdition } = await import("@/lib/api-base");
  const fetcher = vi.spyOn(globalThis, "fetch");
  for (const features of [[], ["pcd"], ["jev", "jev"], ["jev"]]) {
    fetcher.mockResolvedValueOnce(Response.json({ status: "ok", edition: "default", features }));
    expect(await matchesEdition("http://127.0.0.1:9100", "default")).toBe(features.length === 1 && features[0] === "jev");
  }
  expect((await import("./edition")).editionMessages(zh).KnowledgeConfig.jevTitle).toContain("JEV");
  expect((await import("@/lib/retrieval-config")).isSearchStrategy("multi_jev")).toBe(true);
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

it("blocks all exact search requests before reading credentials in an ordinary edition", async () => {
  const fetcher = vi.spyOn(globalThis, "fetch");
  const { api } = await import("@/lib/api");
  await expect(api.indexPcd("source", null)).rejects.toThrow("unavailable");
  await expect(api.searchPcd({ identifier: "sample" })).rejects.toThrow("unavailable");
  await expect(api.pcdPage("source", "index", 1)).rejects.toThrow("unavailable");
  expect(fetcher).not.toHaveBeenCalled();
});

it("keeps only valid aircraft row locators in streamed and saved citations", async () => {
  const pcd = { index_id: "sheet", filename: "test.pdf", code: "PCD-T1-FX5-B", page: 1, row_no: 3 };
  const citation = { n: 4, source_id: "source", chunk_id: null, heading: "PCD", snippet: "row", score: 0, pcd };
  const input = { citations: [citation, { ...citation, pcd: { ...pcd, index_id: "../bad" } }] };
  expect((await import("@/lib/agent-run-activity")).citationsFromArtifacts(input)).toEqual([]);
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
  vi.resetModules();
  const { citationsFromArtifacts } = await import("@/lib/agent-run-activity");
  expect(citationsFromArtifacts(input)).toEqual([{ ...citation, kind: "internal" }]);
  const citations = [true, false, "true"].map((simulated, n) => ({
    ...citation, n: n + 1, pcd: { ...pcd, simulated },
  }));
  expect(citationsFromArtifacts({ citations }).map(item => item.pcd)).toStrictEqual([
    { ...pcd, simulated: true }, pcd, pcd,
  ]);
});

it("applies a selected profile to both languages and verifies the exact enabled features", async () => {
  const base = "http://127.0.0.1:9102";
  vi.stubEnv("NEXT_PUBLIC_API_BASE", base);
  vi.stubEnv("NEXT_PUBLIC_AIM_EDITION", "b");
  vi.stubEnv("NEXT_PUBLIC_AIM_PRODUCT", "Manufacturing");
  vi.stubEnv("NEXT_PUBLIC_AIM_SLOGAN", "Search instructions");
  vi.stubEnv("NEXT_PUBLIC_AIM_PCD", "1");
  vi.stubEnv("NEXT_PUBLIC_AIM_JEV", "0");
  const { editionMessages } = await import("./edition");
  const { DEFAULT_AGENT_NAME } = await import("@/lib/branding");
  for (const catalog of [en, zh]) {
    const messages = editionMessages(catalog);
    expect(messages.Metadata.productName).toBe("Manufacturing");
    expect(messages.Login.hero).toBe("Search instructions");
    expect(messages.AppSidebar).not.toHaveProperty("brandTagline");
    expect(DEFAULT_AGENT_NAME).toBe(messages.Metadata.productName);
    expect(messages.Login.submit).toBe(catalog.Login.submit);
    for (const key of pcdNamespaces) expect(messages[key]).toEqual(catalog[key]);
  }
  const { matchesEdition } = await import("@/lib/api-base");
  const fetcher = vi.spyOn(globalThis, "fetch");
  for (const features of [[], ["pcd", "unknown"], ["unknown"], ["pcd"]]) {
    fetcher.mockResolvedValueOnce(Response.json({ status: "ok", edition: "b", features }));
    expect(await matchesEdition(base, "b")).toBe(features.length === 1 && features[0] === "pcd");
  }
});
