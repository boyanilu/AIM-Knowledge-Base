import { API_BASE } from "./api";
import { getToken } from "./auth";
import { editionFetch } from "./edition";
import type { Citation, ImageCitationRef } from "./types";

export const AUTH_ASSET_IMAGE_RE = /^\/api\/v1\/sources\/[^/]+\/assets\/[^/]+\/images\/.+/;
const RELATIVE_ASSET_IMAGE_RE = /^(?:\.\/)?([^/\\]+\.assets)\/images\/(.+)$/;

export function isPublishedAssetUrl(url: string, sourceId: string): boolean {
  const parts = /^\/api\/v1\/sources\/([^/?#]+)\/assets\/([^/?#]+)\/images\/([^?#]+)\?publication=([^&#?]+)$/.exec(url);
  if (!parts || !sourceId || /\s/.test(url)) return false;
  try {
    const [source, directory, ...path] = [parts[1], parts[2], ...parts[3].split("/")].map(decodeURIComponent);
    const publication = decodeURIComponent(parts[4].replace(/\+/g, " "));
    return source === sourceId && directory.endsWith(".assets") && !!publication.trim()
      && !/\p{Cc}/u.test(publication)
      && [source, directory, ...path].every((part) =>
        part && part !== "." && part !== ".." && !/[/\\\p{Cc}]/u.test(part),
      );
  } catch {
    return false;
  }
}

export type ImageSource = { citation: Citation; refs: ImageCitationRef[] };

export function indexImageSources(citations: Iterable<Citation>) {
  const sources = new Map<string, ImageSource | null>();
  for (const citation of citations) {
    for (const ref of citation.image_refs ?? []) {
      const url = ref.image_url;
      if (!citation.source_id || !isPublishedAssetUrl(url, citation.source_id)) continue;
      const existing = sources.get(url);
      if (existing === undefined) {
        sources.set(url, { citation, refs: [ref] });
      } else if (existing && existing.citation.chunk_id !== citation.chunk_id) {
        sources.set(url, null);
      } else if (existing && !existing.refs.some((item) => item.input_index === ref.input_index)) {
        existing.refs.push(ref);
      }
    }
  }
  return sources;
}

const authAssetBlobCache = new Map<string, {
  readers: number;
  controller: AbortController;
  url: Promise<string | null>;
}>();

function safeDecode(value: string): string {
  try {
    return decodeURIComponent(value);
  } catch {
    return value;
  }
}

export function resolveAssetImage(src: string, sourceIds: readonly string[]): string | undefined {
  if (AUTH_ASSET_IMAGE_RE.test(src)) return src;
  const match = RELATIVE_ASSET_IMAGE_RE.exec(src);
  if (!match || sourceIds.length !== 1) return;
  const assetsDir = encodeURIComponent(safeDecode(match[1]));
  const imagePath = safeDecode(match[2])
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return `/api/v1/sources/${encodeURIComponent(sourceIds[0])}/assets/${assetsDir}/images/${imagePath}`;
}

function resolveAuthAssetUrl(src: string): string {
  const apiRoot = API_BASE.replace(/\/api\/v1\/?$/, "");
  return `${apiRoot}${src}`;
}

async function downloadAssetImage(candidate: string, signal: AbortSignal): Promise<string | null> {
  try {
    const token = getToken();
    const response = await editionFetch(resolveAuthAssetUrl(candidate), {
      headers: token ? { Authorization: `Bearer ${token}` } : {},
      signal,
    });
    if (!response.ok) return null;
    const blob = await response.blob();
    return signal.aborted ? null : URL.createObjectURL(blob);
  } catch {
    return null;
  }
}

export function retainAssetImage(candidate: string) {
  if (!AUTH_ASSET_IMAGE_RE.test(candidate)) {
    return { url: Promise.resolve(null), release() {} };
  }
  let entry = authAssetBlobCache.get(candidate);
  if (!entry) {
    const controller = new AbortController();
    entry = { readers: 0, controller, url: downloadAssetImage(candidate, controller.signal) };
    authAssetBlobCache.set(candidate, entry);
  }
  const shared = entry;
  shared.readers++;
  return {
    url: shared.url,
    release() {
      if (--shared.readers > 0) return;
      authAssetBlobCache.delete(candidate);
      shared.controller.abort();
      void shared.url.then((url) => { if (url) URL.revokeObjectURL(url); });
    },
  };
}
