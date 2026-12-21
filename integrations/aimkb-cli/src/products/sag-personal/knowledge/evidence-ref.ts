import { CliError, exitCodes } from "../../../shared/cli/errors.js";

export interface LocalEvidenceRef {
  readonly v: 1;
  readonly sourceId: string;
  readonly chunkId: string;
}

const MAX_REF_LENGTH = 4096;

// Only these three fields belong in the locator. It conveys no authorization.
function isReference(value: unknown): value is LocalEvidenceRef {
  if (!value || typeof value !== "object" || Array.isArray(value)) return false;
  const fields = value as Record<string, unknown>;
  return Object.keys(fields).length === 3
    && Object.hasOwn(fields, "v") && fields.v === 1
    && Object.hasOwn(fields, "sourceId") && typeof fields.sourceId === "string" && !!fields.sourceId.trim()
    && Object.hasOwn(fields, "chunkId") && typeof fields.chunkId === "string" && !!fields.chunkId.trim();
}

function invalid(): never {
  throw new CliError("INVALID_ARGUMENT", "Invalid or non-canonical local evidence reference", {
    exitCode: exitCodes.invalidArgument,
  });
}

function canonicalReference(ref: unknown): string | undefined {
  if (!isReference(ref)) return;
  const { sourceId, chunkId } = ref;
  if (sourceId.length + chunkId.length > MAX_REF_LENGTH) return;
  const json = JSON.stringify({ v: 1, sourceId, chunkId });
  const encoded = Buffer.from(json, "utf8").toString("base64url");
  return encoded.length <= MAX_REF_LENGTH ? encoded : undefined;
}

export function encodeLocalEvidenceRef(ref: LocalEvidenceRef): string {
  return canonicalReference(ref) ?? invalid();
}

// IDs are opaque. Do not turn a misplaced URL, file path or authentication
// header into a portable reference. Preserve punctuation inside genuine IDs.
function looksLikeLocationOrAuth(id: string): boolean {
  return /^(?:[a-z][a-z\d+.-]*:\/\/|[a-z]:[\\/]|[\\/]|\.{1,2}[\\/]|authorization\s*:|bearer\s+|eyJ[\w-]+\.[\w-]+\.[\w-]+$)/iu.test(id.trim());
}

export function sectionEvidenceRef(sourceId: unknown, chunkId: unknown): string | undefined {
  if (typeof sourceId !== "string" || typeof chunkId !== "string"
    || looksLikeLocationOrAuth(sourceId) || looksLikeLocationOrAuth(chunkId)) return;
  return canonicalReference({ v: 1, sourceId, chunkId });
}

export function decodeLocalEvidenceRef(encoded: string): LocalEvidenceRef {
  if (typeof encoded !== "string" || encoded.length > MAX_REF_LENGTH || !/^[A-Za-z0-9_-]+$/u.test(encoded)) {
    invalid();
  }
  let ref: unknown;
  try {
    ref = JSON.parse(Buffer.from(encoded, "base64url").toString("utf8"));
  } catch {
    invalid();
  }
  // Reject alternate key order, duplicate keys, extra whitespace, non-zero
  // trailing bits and malformed UTF-8 even if Node accepts them when parsing.
  if (!isReference(ref) || encodeLocalEvidenceRef(ref) !== encoded) invalid();
  return ref;
}
