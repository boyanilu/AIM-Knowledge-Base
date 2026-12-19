import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import type { RuntimeContext } from "../runtime-context.js";
import { decodeLocalEvidenceRef, sectionEvidenceRef } from "./evidence-ref.js";
import { getChunkJson } from "./local-api.js";

export const DEFAULT_MAX_READ_CHARS = 40_000;

export interface ChunkOptions {
  evidenceRef?: string;
  source?: string;
  chunk?: string;
  offset?: string;
  maxChars?: string;
}

function invalid(message: string): never {
  throw new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });
}

function integer(value: string, option: string, minimum: number) {
  const number = Number(value);
  if (!/^\d+$/u.test(value) || !Number.isSafeInteger(number) || number < minimum) {
    invalid(option + " must be a safe integer >= " + minimum);
  }
  return number;
}

export function parseChunkRequest(options: ChunkOptions) {
  const { evidenceRef, source, chunk } = options;
  const usage = "Specify either --evidence-ref or both --source and --chunk";
  let sourceId: string;
  let chunkId: string;
  if (evidenceRef !== undefined) {
    if (source !== undefined || chunk !== undefined) invalid(usage);
    ({ sourceId, chunkId } = decodeLocalEvidenceRef(evidenceRef));
  } else {
    if (source === undefined || chunk === undefined) invalid(usage);
    sourceId = source;
    chunkId = chunk;
  }
  const ref = sectionEvidenceRef(sourceId, chunkId);
  if (!ref) invalid("Invalid source or chunk ID");
  return {
    sourceId, chunkId, evidenceRef: ref,
    offset: integer(options.offset ?? "0", "--offset", 0),
    maxChars: options.maxChars === undefined ? undefined : integer(options.maxChars, "--max-chars", 1),
  };
}

// Accept either wire spelling, but never let a conflicting alias mask a mismatch.
function matchesId(data: Record<string, unknown>, snake: string, camel: string, expected: string) {
  const ids = [snake, camel].filter(key => Object.hasOwn(data, key));
  return ids.length > 0 && ids.every(key => data[key] === expected);
}

export async function readChunk(
  context: Pick<RuntimeContext<unknown>, "connection" | "clientOptions">,
  request: ReturnType<typeof parseChunkRequest>,
) {
  const { sourceId, chunkId, evidenceRef, offset } = request;
  const limit = context.connection.profile?.defaults?.maxReadChars ?? DEFAULT_MAX_READ_CHARS;
  const maxChars = Math.min(request.maxChars ?? limit, limit);
  let data: Record<string, unknown>;
  try {
    data = await getChunkJson(context.clientOptions, sourceId, chunkId);
  } catch (error) {
    if (error instanceof CliError && error.code === "RESOURCE_NOT_FOUND"
      && (error.metadata.status === 404 || error.metadata.status === 410)
      && error.metadata.problemCode !== "route_not_allowed") {
      throw new CliError(error.code, "Chunk not found. The evidence may have expired.", {
        exitCode: error.exitCode, status: error.metadata.status,
        hint: "Run aimkb search again to obtain a fresh evidence reference.",
      });
    }
    throw error;
  }

  if (!matchesId(data, "source_id", "sourceId", sourceId)
    || !matchesId(data, "chunk_id", "chunkId", chunkId)) {
    throw new CliError("INVALID_RESPONSE", "Cannot verify the requested source and chunk IDs", {
      exitCode: exitCodes.internalError,
    });
  }
  const text = data.content === undefined ? data.text : data.content;
  if (typeof text !== "string") {
    throw new CliError("INVALID_RESPONSE", "Expected a string for chunk content", {
      exitCode: exitCodes.internalError,
    });
  }

  // Count all code points while retaining only one page. Do not normalize
  // whitespace, line endings, or Markdown asset URLs with publication queries.
  const page: string[] = [];
  let total = 0;
  for (const point of text) {
    if (total >= offset && page.length < maxChars) page.push(point);
    total++;
  }
  const next = offset + page.length;
  const heading = data.heading;
  const sourceName = data.source_name ?? data.sourceName;
  const label = (typeof heading === "string" && heading.trim())
    || (typeof sourceName === "string" && sourceName.trim());
  return {
    source_id: sourceId, chunk_id: chunkId, evidence_ref: evidenceRef,
    title: label ? label + " (" + chunkId + ")" : sourceId + "/" + chunkId,
    ...(typeof sourceName === "string" ? { source_name: sourceName } : {}),
    ...(typeof heading === "string" ? { heading } : {}),
    ...(typeof data.rank === "number" ? { rank: data.rank } : {}),
    ...(typeof data.document_id === "string" ? { document_id: data.document_id } : {}),
    ...(data.publication !== undefined ? { publication: data.publication } : {}),
    ...(typeof data.publication_id === "string" ? { publication_id: data.publication_id } : {}),
    content: page.join(""), offset, total_chars: total, max_chars: maxChars,
    ...(next < total ? { next_offset: next } : {}),
  };
}
