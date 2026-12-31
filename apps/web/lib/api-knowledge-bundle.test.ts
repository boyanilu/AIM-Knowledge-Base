import { afterEach, describe, expect, it, vi } from "vitest";

import * as clientLocale from "@/i18n/client";
import { api } from "./api";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

function jsonResponse(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function knowledgeBundleTransfer(status: string, decisionToken?: string | null, conflicts: unknown[] = []) {
  return {
    transfer_id: "import-1",
    direction: "import",
    status,
    progress: 0,
    source_ids: [],
    sources: [],
    imported_sources: [],
    include_originals: true,
    include_vectors: true,
    allowed_actions: [],
    decision_token: decisionToken ?? null,
    conflicts,
    record_counts: {},
    progress_detail: {},
    validation_report: null,
    artifact_name: null,
    error: null,
    created_at: "2026-12-08T00:00:00Z",
    updated_at: "2026-12-08T00:00:00Z",
  };
}

it("keeps document names in the localized image index conflict when exporting", async () => {
  vi.spyOn(clientLocale, "readClientLocale").mockReturnValue("en-US");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(jsonResponse({ error: {
    code: "image_index_incomplete", message: "图片索引尚未完成", incomplete_image_documents: "Reports / 第五章.pdf",
  } }, 409)));
  await expect(api.exportKnowledgeBundle({ all_sources: true })).rejects.toMatchObject({
    status: 409, code: "image_index_incomplete",
    message: expect.stringContaining("Image indexing is incomplete for Reports / 第五章.pdf"),
  });
});

it("cancels a knowledge bundle export by its encoded transfer ID", async () => {
  const fetchMock = vi.fn().mockResolvedValue(jsonResponse({
    ...knowledgeBundleTransfer("cancelled"), transfer_id: "export/1", direction: "export",
  }));
  vi.stubGlobal("fetch", fetchMock);
  const result = await api.cancelKnowledgeBundleExport("export/1");
  const [url, options] = fetchMock.mock.calls[0];
  expect(String(url)).toMatch(/\/knowledge-bundle\/exports\/export%2F1$/);
  expect(options.method).toBe("DELETE");
  expect(result).toMatchObject({ id: "export/1", status: "CANCELLED" });
});

describe("knowledge bundle import decision API", () => {
  it("drops the obsolete target_source_id from an overwrite decision request", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", "token-1")))
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("queued")));
    vi.stubGlobal("fetch", fetchMock);

    const obsoleteCaller = { action: "overwrite" as const, target_source_id: "local-a" };
    await api.decideKnowledgeBundleImport("import-1", obsoleteCaller);

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [url, options] = fetchMock.mock.calls[1];
    expect(String(url)).toMatch(/\/knowledge-bundle\/imports\/import-1\/decision$/);
    expect(options?.method).toBe("POST");
    expect(JSON.parse(String(options?.body))).toEqual({ action: "update", decision_token: "token-1" });
  });

  it("forwards individual choices, including an explicit new source, on update", async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", "token-1")))
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("queued")));
    vi.stubGlobal("fetch", fetchMock);
    const targets = { a: "local-a", b: null };
    await api.decideKnowledgeBundleImport("import-1", { action: "overwrite", target_source_ids: targets });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      action: "update", decision_token: "token-1", target_source_ids: targets,
    });
  });

  it("maps create_new to the new action", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", "token-1")))
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("queued")));
    vi.stubGlobal("fetch", fetchMock);

    const result = await api.decideKnowledgeBundleImport("import-1", { action: "create_new" });

    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      action: "new",
      decision_token: "token-1",
    });
    expect(result.status).toBe("QUEUED");
  });

  it("forwards an explicitly selected vector reset with the import decision", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", "token-1")))
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("queued")));
    vi.stubGlobal("fetch", fetchMock);

    await api.decideKnowledgeBundleImport("import-1", {
      action: "create_new",
      reset_vectors: true,
    });

    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body))).toEqual({
      action: "new",
      decision_token: "token-1",
      reset_vectors: true,
    });
  });

  it("refuses to decide without a token and only issues the lookup GET", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", null)));
    vi.stubGlobal("fetch", fetchMock);

    await expect(
      api.decideKnowledgeBundleImport("import-1", { action: "create_new" }),
    ).rejects.toMatchObject({ code: "knowledge_bundle_decision_required" });

    expect(fetchMock).toHaveBeenCalledTimes(1);
    const [url, options] = fetchMock.mock.calls[0];
    expect(String(url)).toMatch(/\/knowledge-bundle\/transfers\/import-1$/);
    expect(options?.method ?? "GET").toBe("GET");
  });

  it("sends a single update action with the token when every conflict declares a target", async () => {
    const conflicts = [
      {
        bundle_source_id: "src-a",
        source_name: "Alpha",
        target_source_id: "local-a",
        target_source_name: "Alpha Local",
      },
      {
        bundle_source_id: "src-b",
        source_name: "Beta",
        target_source_id: "local-b",
        target_source_name: "Beta Local",
      },
    ];
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("decision_required", "token-1", conflicts)))
      .mockResolvedValueOnce(jsonResponse(knowledgeBundleTransfer("queued")));
    vi.stubGlobal("fetch", fetchMock);

    await api.decideKnowledgeBundleImport("import-1", { action: "overwrite" });

    expect(fetchMock).toHaveBeenCalledTimes(2);
    const [url, options] = fetchMock.mock.calls[1];
    expect(String(url)).toMatch(/\/knowledge-bundle\/imports\/import-1\/decision$/);
    expect(options?.method).toBe("POST");
    expect(JSON.parse(String(options?.body))).toEqual({ action: "update", decision_token: "token-1" });
  });
});

describe("knowledge bundle transfer response normalization", () => {
  it("maps a real protocol response with only transfer_id to id and DECISION_REQUIRED", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      jsonResponse({
        ...knowledgeBundleTransfer("decision_required", "token-1"),
        include_vectors: false,
        sources: [{ source_id: "src-a", slug: "alpha" }],
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    const result = await api.getKnowledgeBundleTransfer("import-1");

    expect(result.id).toBe("import-1");
    expect(result.status).toBe("DECISION_REQUIRED");
    expect(result.decision_token).toBe("token-1");
    expect(result.include_vectors).toBe(false);
    expect(result.sources).toEqual([{ source_id: "src-a", slug: "alpha" }]);
  });

  it("rejects a non-standard response that only carries id", async () => {
    const fetchMock = vi.fn().mockResolvedValueOnce(
      jsonResponse({
        id: "import-1",
        direction: "import",
        status: "decision_required",
        progress: 0,
      }),
    );
    vi.stubGlobal("fetch", fetchMock);

    await expect(api.getKnowledgeBundleTransfer("import-1")).rejects.toMatchObject({
      code: "invalid_knowledge_bundle_transfer",
    });
  });
});
