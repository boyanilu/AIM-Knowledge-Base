/** @vitest-environment jsdom */

import { afterEach, describe, expect, it, vi } from "vitest";

import { api, ApiError } from "./api";
import { clearToken, setToken } from "./auth";
import { captureException } from "./error-log";

class FakeXMLHttpRequest {
  static instances: FakeXMLHttpRequest[] = [];
  static nextResponse = {
    status: 201,
    body: '{"id":"doc-1","status":"pending"}',
    headers: { "X-Request-Id": "request-success" },
  };

  status = 0;
  responseText = "";
  onload: (() => void) | null = null;
  onerror: (() => void) | null = null;
  upload = {} as XMLHttpRequestUpload;
  body?: FormData;
  readonly requestHeaders = new Map<string, string>();
  private readonly responseHeaders: Record<string, string>;

  constructor() {
    FakeXMLHttpRequest.instances.push(this);
    this.responseHeaders = FakeXMLHttpRequest.nextResponse.headers;
  }

  open() {}

  setRequestHeader(name: string, value: string) {
    this.requestHeaders.set(name, value);
  }

  getResponseHeader(name: string) {
    return this.responseHeaders[name] ?? null;
  }

  send(body: FormData) {
    this.body = body;
    this.status = FakeXMLHttpRequest.nextResponse.status;
    this.responseText = FakeXMLHttpRequest.nextResponse.body;
    queueMicrotask(() => this.onload?.());
  }
}

function setResponse(response: typeof FakeXMLHttpRequest.nextResponse) {
  FakeXMLHttpRequest.nextResponse = response;
}

afterEach(() => {
  clearToken();
  FakeXMLHttpRequest.instances = [];
  setResponse({
    status: 201,
    body: '{"id":"doc-1","status":"pending"}',
    headers: { "X-Request-Id": "request-success" },
  });
  vi.unstubAllGlobals();
});

describe("unauthorized request ownership", () => {
  function unauthorizedResponse() {
    return new Response('{"error":{"code":"auth_error","message":"expired"}}', {
      status: 401,
      headers: { "Content-Type": "application/json" },
    });
  }

  it("leaves choice endpoint 401 handling to the storage bootstrap gate", async () => {
    const location = { href: "http://localhost/", host: "localhost" };
    vi.stubGlobal("window", { location });
    setToken("expired-token");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(unauthorizedResponse()));

    await expect(api.chooseStorageBootstrap("fresh")).rejects.toMatchObject({
      status: 401,
    } satisfies Partial<ApiError>);

    expect(document.cookie).toContain("expired-token");
    expect(location.href).toBe("http://localhost/");
  });

  it.each([
    ["request", () => api.capabilities()],
    ["stream", () => api.streamGlobalSearch({ query: "test" }, {
      onResult: vi.fn(), onSummaryDelta: vi.fn(), onCompleted: vi.fn(),
    })],
  ] as const)("clears expired credentials and preserves the browser destination for a %s", async (_name, run) => {
    const destination = "/settings?tab=integrations&section=devices#active";
    const { host, pathname, search, hash, href } = new URL(destination, "http://localhost");
    const location = { host, pathname, search, hash, href, replace: vi.fn() };
    vi.stubGlobal("window", { location });
    setToken("expired-token");
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(unauthorizedResponse()));

    await expect(run()).rejects.toMatchObject({ status: 401 });

    expect(document.cookie).not.toContain("expired-token");
    expect(location.replace).toHaveBeenCalledOnce();
    const login = new URL(location.replace.mock.lastCall?.[0], href);
    expect(login.pathname).toBe("/login");
    expect(login.searchParams.get("next")).toBe(destination);
  });

  it("does not overwrite the pending destination on the login page", async () => {
    const href = "http://localhost/login?next=%2Fknowledge";
    const location = { href, host: "localhost", pathname: "/login", search: "?next=%2Fknowledge", hash: "" };
    vi.stubGlobal("window", { location });
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(unauthorizedResponse()));

    await expect(api.capabilities()).rejects.toMatchObject({ status: 401 });
    expect(location.href).toBe(href);
  });
});

it("checks a draft attachment with a fresh authenticated byte range and distinguishes missing files from outages", async () => {
  setToken("test-token");
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response("x", { status: 206, headers: { "Content-Type": "image/png" } }))
    .mockResolvedValueOnce(new Response(null, { status: 404, headers: { "X-Request-Id": "missing" } }))
    .mockResolvedValueOnce(new Response(null, { status: 503, headers: { "X-Request-Id": "unavailable" } }));
  vi.stubGlobal("fetch", fetch);
  await expect(api.attachmentExists("draft.png")).resolves.toBe(true);
  const [url, options] = fetch.mock.calls[0];
  expect(url).toMatch(/\/api\/v1\/attachments\/draft\.png$/);
  expect(options.cache).toBe("no-store");
  const headers = new Headers(options.headers);
  expect(headers.get("authorization")).toBe("Bearer test-token");
  expect(headers.get("range")).toBe("bytes=0-0");
  await expect(api.attachmentExists("missing.png")).resolves.toBe(false);
  await expect(api.attachmentExists("draft.png")).rejects.toMatchObject({ status: 503 });
});

describe("document restart confirmation", () => {
  it("retains the server reason and opaque confirmation token", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(JSON.stringify({
      error: {
        code: "document_restart_required", message: "Confirm processing again",
        restart_reason: "resume_configuration_changed", confirmation_token: "confirmed-target-token",
      },
    }), { status: 409 })));
    await expect(api.resumeDocument("source-1", "doc-1")).rejects.toMatchObject({
      code: "document_restart_required", restartReason: "resume_configuration_changed",
      confirmationToken: "confirmed-target-token",
    });
  });

  it("sends the exact confirmation token to the existing reprocess endpoint", async () => {
    let requestBody: BodyInit | null | undefined;
    vi.stubGlobal("fetch", async (_url: string, options: RequestInit) => {
      requestBody = options.body;
      return new Response('{"id":"replacement-job"}', {
        status: 200, headers: { "Content-Type": "application/json" },
      });
    });
    const job = await api.reprocessDocument("source-1", "doc-1", "confirmed-target-token");
    expect(job.id).toBe("replacement-job");
    expect(typeof requestBody).toBe("string");
    expect(JSON.parse(String(requestBody))).toEqual({ confirmation_token: "confirmed-target-token" });
  });
});

it("keeps the embedding rebuild scope and token together and omits drafts for image backfills", async () => {
  const bodies: unknown[] = [];
  vi.stubGlobal("fetch", async (_url: string, options: RequestInit) => {
    bodies.push(JSON.parse(String(options.body)));
    return new Response("{}", { headers: { "Content-Type": "application/json" } });
  });
  const draft = { embedding_api_key: "draft-key", embedding_model: "draft-model" };
  await api.previewEmbeddingReset(draft);
  await api.startEmbeddingReset(draft, "all-token");
  await api.previewEmbeddingReset(draft, "images_only");
  await api.startEmbeddingReset(draft, "images-token", "images_only");
  expect(bodies).toEqual([
    { scope: "all", target: draft },
    { scope: "all", target: draft, confirmation_token: "all-token" },
    { scope: "images_only", target: {} },
    { scope: "images_only", target: {}, confirmation_token: "images-token" },
  ]);
});

it("reports an unreadable success once and preserves the request ID on ApiError", async () => {
  setToken("test-token");
  const fetch = vi.fn()
    .mockResolvedValueOnce(new Response("private-payload", {
      headers: { "Content-Type": "application/json", "X-Request-Id": "bad-json" },
    }))
    .mockResolvedValue({ ok: true });
  vi.stubGlobal("fetch", fetch);
  const error = await api.capabilities().catch((reason) => reason);
  expect(error).toBeInstanceOf(ApiError);
  expect(error).toMatchObject({ code: "invalid_response", status: 200, requestId: "bad-json" });
  captureException("promise", error);
  expect(fetch).toHaveBeenCalledTimes(2);
  const [, report] = fetch.mock.calls[1];
  expect(report.headers["X-Request-Id"]).toBe("bad-json");
  expect(JSON.parse(report.body)).toEqual({ operation: "api", code: "invalid_response" });
});

describe("uploadDocumentWithProgress", () => {
  it("rejects malformed success responses and reports the request ID without the upload contents", async () => {
    setToken("test-token");
    setResponse({ status: 201, body: "private-payload", headers: { "X-Request-Id": "upload-1" } });
    vi.stubGlobal("XMLHttpRequest", FakeXMLHttpRequest);
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", fetch);
    await expect(
      api.uploadDocumentWithProgress("source-1", new File(["private"], "private.txt"), () => {}),
    ).rejects.toMatchObject({ code: "invalid_response", requestId: "upload-1" });
    expect(fetch).toHaveBeenCalledTimes(1);
    const [, request] = fetch.mock.calls[0];
    expect(request.headers["X-Request-Id"]).toBe("upload-1");
    expect(JSON.parse(request.body)).toEqual({ operation: "upload", code: "invalid_response" });
  });

  it("sends the batch ID and leaf filename for a folder upload and returns the document and request ID", async () => {
    vi.stubGlobal("XMLHttpRequest", FakeXMLHttpRequest);
    const file = new File(["# note"], "note.md", { type: "text/markdown" });
    Object.defineProperty(file, "webkitRelativePath", { value: "notes/one/note.md" });

    const result = await api.uploadDocumentWithProgress(
      "source-1",
      file,
      () => {},
      undefined,
      { folderImportId: "018f5f7e-89ab-7def-8123-0123456789a0" },
    );

    expect(result).toMatchObject({
      document: { id: "doc-1", status: "pending" },
      requestId: "request-success",
    });
    expect(FakeXMLHttpRequest.instances).toHaveLength(1);
    const uploaded = FakeXMLHttpRequest.instances[0].body?.get("file") as File;
    expect(uploaded).toMatchObject({ name: file.name, size: file.size, type: file.type });
    expect(uploaded.webkitRelativePath).toBeFalsy();
    expect(FakeXMLHttpRequest.instances[0].requestHeaders.get("X-SAG-Folder-Import-Id")).toBe(
      "018f5f7e-89ab-7def-8123-0123456789a0",
    );
  });

  it("omits the folder import header when no batch is supplied", async () => {
    vi.stubGlobal("XMLHttpRequest", FakeXMLHttpRequest);

    await api.uploadDocumentWithProgress(
      "source-1",
      new File(["# note"], "note.md", { type: "text/markdown" }),
      () => {},
    );

    expect(FakeXMLHttpRequest.instances[0].requestHeaders.has("X-SAG-Folder-Import-Id")).toBe(false);
  });

  it("exposes a failed response envelope request ID on ApiError", async () => {
    setResponse({
      status: 422,
      body: '{"error":{"message":"文件夹导入批次标识无效","request_id":"request-rejected"}}',
      headers: { "X-Request-Id": "request-header" },
    });
    vi.stubGlobal("XMLHttpRequest", FakeXMLHttpRequest);

    await expect(
      api.uploadDocumentWithProgress(
        "source-1",
        new File(["# note"], "note.md", { type: "text/markdown" }),
        () => {},
      ),
    ).rejects.toMatchObject({
      status: 422,
      code: "upload_failed",
      requestId: "request-rejected",
    } satisfies Partial<ApiError>);
  });
});
