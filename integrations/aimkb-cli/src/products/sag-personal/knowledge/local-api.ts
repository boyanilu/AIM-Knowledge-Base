import { SagSdkError } from "@zleap-ai/sag-sdk";
import { normalizeApiBasePath, normalizeSagOrigin } from "@zleap-ai/sag-sdk/personal";
import { toPersonalCliError, type SagClientOptions } from "./client.js";
import { resolveSearchImage } from "./search-images.js";
import { isValidImage } from "./image-format.js";

export function isLoopback(origin: string): boolean {
  const { hostname } = new URL(origin);
  return hostname === "localhost" || hostname === "[::1]" || /^127(?:\.\d+){3}$/u.test(hostname);
}

export function httpError(status: number) {
  const code = status === 401 ? "AUTH_REQUIRED"
    : status === 403 ? "PERMISSION_DENIED"
    : status === 404 || status === 405 || status === 410 ? "RESOURCE_NOT_FOUND"
    : status === 429 ? "RATE_LIMITED"
    : status >= 500 ? "SERVICE_NOT_READY"
    : "INVALID_RESPONSE";
  return new SagSdkError(code, "SAG request failed with HTTP " + status, { status });
}

// Only allow known, read-only routes missing from the public SDK. The SDK's
// session/transport is not public, so use the same resolved request options.
export async function getLocalJson(
  options: SagClientOptions,
  path: "/system/dsh",
): Promise<Record<string, unknown>> {
  const origin = normalizeSagOrigin(options.origin);
  const base = normalizeApiBasePath(options.apiBasePath);
  if (!isLoopback(origin) || base.endsWith("/client/v1/api") || path !== "/system/dsh") {
    throw toPersonalCliError(new SagSdkError("INVALID_ARGUMENT", "Unsupported local SAG route"));
  }
  return authenticatedJson(options, origin + base + path);
}

// The SDK URL-encodes IDs, but URL parsing still collapses "." and "..".
export function isApiId(id: string, apiBasePath?: string): boolean {
  return !!id.trim() && id !== "." && id !== ".." && !/[\\/\u0000-\u001f\u007f\ud800-\udfff]/u.test(id)
    && (!apiBasePath?.endsWith("/client/v1/api") || /^[A-Za-z0-9_-]+$/u.test(id));
}

// Unlike the local connector descriptor, this exact business route is also
// supported by client-v1. Never try a different prefix or identity on failure.
export async function getChunkJson(options: SagClientOptions, sourceId: string, chunkId: string) {
  const origin = normalizeSagOrigin(options.origin);
  const base = normalizeApiBasePath(options.apiBasePath);
  function segment(id: string) {
    if (!isApiId(id, base)) {
      throw toPersonalCliError(new SagSdkError("INVALID_ARGUMENT", "Invalid source or chunk ID for this API"));
    }
    return encodeURIComponent(id);
  }
  const path = "/sources/" + segment(sourceId) + "/chunks/" + segment(chunkId);
  return authenticatedJson(options, origin + base + path);
}

export async function searchPcdJson(options: SagClientOptions, filters: Record<string, unknown>) {
  const origin = normalizeSagOrigin(options.origin);
  const base = normalizeApiBasePath(options.apiBasePath);
  if (!isLoopback(origin) || !["/api/v1", "/client/v1/api"].includes(base)) {
    throw toPersonalCliError(new SagSdkError("CONFIG_CONFLICT", "Expected the selected edition's local API"));
  }
  return authenticatedJson(options, origin + base + "/manufacturing/pcd/search", JSON.stringify(filters));
}

async function pcdConflict(response: Response): Promise<SagSdkError> {
  const payload = await response.json().catch((cause: unknown) => {
    if (cause instanceof SyntaxError) return null;
    throw cause;
  });
  const code = payload?.error?.code;
  const known = code === "pcd_index_review_required" || code === "pcd_publication_changed";
  const message = code === "pcd_index_review_required"
    ? "Duplicate PCD control items. Review the document and rebuild its index before searching again."
    : code === "pcd_publication_changed"
      ? "The PCD publication changed. Rerun the search against the current publication."
      : "PCD conflict. Check for a publication change or an index that needs rebuilding before searching again.";
  return new SagSdkError("DOCUMENT_NOT_READY", message, { status: 409, ...(known ? { problemCode: code } : {}) });
}

function authenticatedJson(options: SagClientOptions, url: string, body?: string) {
  return requestAuthenticated(options, url, "application/json", async response => {
    const value: unknown = await response.json();
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      throw new SagSdkError("INVALID_RESPONSE", "Expected a SAG JSON object");
    }
    return value as Record<string, unknown>;
  }, body);
}

// Only the route-specific functions above and below may supply a URL.
async function requestAuthenticated<T>(
  options: SagClientOptions, url: string, accept: string, read: (response: Response) => Promise<T>,
  body?: string,
): Promise<T> {
  let token: string | undefined;
  try {
    token = typeof options.token === "function" ? await options.token() : options.token;
  } catch (error) {
    throw toPersonalCliError(error);
  }
  if (!token) {
    throw toPersonalCliError(new SagSdkError("AUTH_REQUIRED", "SAG authentication required"));
  }
  const json = accept === "application/json";
  if (!json) {
    // The normalized asset URL is part of the receipt. Reject accidental
    // placement of the active credential in an ID, file name or publication.
    const asset = new URL(url);
    const fields = [...asset.pathname.split("/").map(decodeURIComponent), ...asset.searchParams.values()];
    if (fields.some(value => value === token || (token.length >= 8 && value.includes(token)))) {
      throw toPersonalCliError(new SagSdkError("INVALID_ARGUMENT", "Invalid image asset URL"));
    }
  }
  const timeout = json ? options.timeoutMs ?? 15_000 : Math.min(options.timeoutMs ?? 30_000, 30_000);
  const signal = AbortSignal.timeout(timeout);
  let response: Response | undefined;
  try {
    response = await (options.fetchImplementation ?? fetch)(url, {
      ...(body !== undefined ? { method: "POST", body } : {}),
      headers: {
        Accept: accept, Authorization: "Bearer " + token,
        ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
        ...(!json ? { "Accept-Encoding": "identity" } : {}),
      },
      redirect: json ? "error" : "manual",
      signal,
    });
    if (!response.ok) {
      if (response.status === 409 && body !== undefined && url.endsWith("/manufacturing/pcd/search")) {
        throw await pcdConflict(response);
      }
      if (body !== undefined && (response.status === 400 || response.status === 422)) {
        throw new SagSdkError("INVALID_ARGUMENT", "Check the search filters and source IDs", { status: response.status });
      }
      if (!json && response.status >= 300 && response.status < 400) {
        throw new SagSdkError("INVALID_RESPONSE", "Image redirects are not allowed", { status: response.status });
      }
      if (json && response.status === 404) {
        const error = await response.json().catch((cause: unknown) => {
          if (cause instanceof SyntaxError) return null;
          throw cause;
        });
        if (error?.error === "route_not_allowed") {
          throw new SagSdkError("RESOURCE_NOT_FOUND", "Route unavailable for this connection", {
            status: 404, problemCode: "route_not_allowed",
          });
        }
      }
      throw httpError(response.status);
    }
    return await read(response);
  } catch (error) {
    if (error instanceof SagSdkError) throw toPersonalCliError(error);
    const code = signal.aborted ? "REQUEST_TIMEOUT"
      : error instanceof SyntaxError ? "INVALID_RESPONSE" : "NETWORK_UNREACHABLE";
    throw toPersonalCliError(new SagSdkError(code, "SAG request failed"));
  } finally {
    if (response?.body && !response.body.locked) await response.body.cancel().catch(() => {});
  }
}

// DSH's default per-image limit, independent of upload and text page limits.
export const MAX_IMAGE_MIB = 50;
const MAX_IMAGE_BYTES = MAX_IMAGE_MIB * 1024 * 1024;

async function readImageBody(response: Response, expectedType: string): Promise<Buffer> {
  const type = response.headers.get("content-type")?.split(";", 1)[0].trim().toLowerCase();
  const encoding = response.headers.get("content-encoding")?.toLowerCase();
  if (response.status !== 200 || !response.body || response.headers.has("content-range")
    || (encoding && encoding !== "identity")) {
    throw new SagSdkError("INVALID_RESPONSE", "Expected a complete, unencoded image response");
  }
  if (type !== expectedType) {
    throw new SagSdkError("UNSUPPORTED_FILE_TYPE", "Unexpected media type for the requested image");
  }
  const tooLarge = () => new SagSdkError("FILE_TOO_LARGE", `Image exceeds the ${MAX_IMAGE_MIB} MiB limit`);
  const length = response.headers.get("content-length");
  if (length !== null && !/^\d+$/u.test(length)) {
    throw new SagSdkError("INVALID_RESPONSE", "Invalid image length");
  }
  const declared = length === null ? undefined : Number(length);
  if (declared !== undefined && declared > MAX_IMAGE_BYTES) throw tooLarge();

  // Do not trust Content-Length. Enforce the cap while reading chunked bodies
  // and retain a bounded number of allocations even for tiny network chunks.
  let data = Buffer.allocUnsafe(declared ?? 65536);
  let size = 0;
  const reader = response.body.getReader();
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      const end = size + value.byteLength;
      if (end > MAX_IMAGE_BYTES) throw tooLarge();
      if (declared !== undefined && end > declared) {
        throw new SagSdkError("INVALID_RESPONSE", "Incorrect image length");
      }
      if (end > data.length) {
        const next = Buffer.allocUnsafe(Math.min(MAX_IMAGE_BYTES, Math.max(end, data.length * 2)));
        data.copy(next, 0, 0, size);
        data = next;
      }
      data.set(value, size);
      size = end;
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = data.subarray(0, size);
  if ((declared !== undefined && size !== declared) || !isValidImage(bytes, type)) {
    throw new SagSdkError("INVALID_RESPONSE", "Invalid or incomplete image data");
  }
  return bytes;
}

export async function downloadImage(options: SagClientOptions, resource: string) {
  const target = resolveSearchImage(resource, undefined, options);
  if ("error" in target) {
    throw toPersonalCliError(new SagSdkError("INVALID_ARGUMENT", target.error));
  }
  const bytes = await requestAuthenticated(options, target.url, target.mediaType,
    response => readImageBody(response, target.mediaType));
  return { target, bytes };
}
