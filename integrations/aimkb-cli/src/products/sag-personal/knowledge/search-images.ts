import { normalizeApiBasePath, normalizeSagOrigin } from "@zleap-ai/sag-sdk/personal";

export interface ImageEndpoint {
  origin: string;
  apiBasePath?: string;
}

type ImageLocation = { url: string; sourceId: string; name: string; mediaType: string } | { error: string };
const invalid: ImageLocation = { error: "invalid SAG image asset URL" };

// Shared by search and read-image. Never probe the target, switch identities or
// infer a publication from a document ID. Some first-upload URLs have none.
export function resolveSearchImage(
  value: unknown, sourceId: unknown, endpoint: ImageEndpoint,
): ImageLocation {
  if (typeof value !== "string" || !value.trim()) return { error: "missing image URL" };
  const base = normalizeApiBasePath(endpoint.apiBasePath);
  if (base.endsWith("/client/v1/api")) {
    return { error: "client-v1 does not expose image assets" };
  }

  // Check the original path before WHATWG URL parsing removes dot segments
  // or treats backslashes as slashes. An initial ./ is relative to the API.
  const raw = value.trim().replace(/^\.\//u, "");
  if (/[\\#\p{Cc}]/u.test(value) || raw.startsWith("//")
    || (/^[a-z][a-z\d+.-]*:/iu.test(raw) && !/^https?:\/\/[^/]/iu.test(raw))
    || raw.split("?", 1)[0].split("/").some(part => /^(?:\.|%2e){1,2}$/iu.test(part))) {
    return invalid;
  }

  try {
    const origin = normalizeSagOrigin(endpoint.origin);
    const url = new URL(raw, origin);
    if (url.origin !== origin) return { error: "different origin from the connected SAG service" };
    if (url.username || url.password || /^https?:\/\/[^/]*@/iu.test(raw)) return invalid;
    // Validate UTF-8 without reserializing the query via URLSearchParams.
    if (url.search) {
      const query = /^\?publication=([^&]+)$/u.exec(url.search);
      if (!query) return { error: "expected a single publication parameter" };
      const publication = decodeURIComponent(query[1].replace(/\+/gu, " "));
      if (!publication.trim() || /\p{Cc}/u.test(publication)) return invalid;
    }

    // The backend emits /api/v1 even when deployed below a proxy prefix.
    // Also accept sources/... and URLs already carrying the resolved prefix.
    const prefix = [base, "/api/v1"].find(p => url.pathname.startsWith(p + "/sources/"));
    const route = url.pathname.slice(prefix?.length ?? 0);
    const match = /^\/sources\/([^/]+)\/assets\/([^/]+)\/images\/(.+)$/u.exec(route);
    if (!match) return invalid;
    const segments = [match[1], match[2], ...match[3].split("/")].map(decodeURIComponent);
    if (segments.some(part => !part.trim() || /[\\/\p{Cc}]/u.test(part)
      || /%(?:2f|5c|00)/iu.test(part) || /^(?:\.|%2e){1,2}$/iu.test(part))) return invalid;
    const [source, assets] = segments;
    if (typeof sourceId === "string" && sourceId.trim() && source !== sourceId) {
      return { error: "image source does not match the result" };
    }
    // SAG stores parsed images under *.assets. dsh-kg accepts these four
    // media types; the actual response type cannot be verified during search.
    if (!assets.endsWith(".assets")) return invalid;
    const name = segments.at(-1)!;
    const extension = /\.(png|jpe?g|gif|webp)$/iu.exec(name)?.[1].toLowerCase();
    if (!extension) return { error: "unsupported image file type" };
    const mediaType = "image/" + (extension === "jpg" ? "jpeg" : extension);
    return { url: origin + base + route + url.search, sourceId: source, name, mediaType };
  } catch {
    return invalid;
  }
}
