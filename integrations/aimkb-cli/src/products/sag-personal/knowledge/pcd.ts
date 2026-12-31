import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import type { RuntimeContext } from "../runtime-context.js";
import { searchPcdJson } from "./local-api.js";

export const pcdGroups = [
  "document", "row", "device", "fastener", "revision", "drawing", "item", "ref", "layer_count",
  "material", "entry", "middle", "exit", "thickness_mm", "entry_mm", "middle_mm", "exit_mm", "total_mm",
] as const;

// Commander camel-cases --entry-mm and similar option names. Only the three
// integer controls and layer count are numbers. Preserve leading zeros in IDs
// and decimal precision in thicknesses for the server's exact comparisons.
export function pcdFilters(identifier: string | undefined, options: Record<string, string | string[]>) {
  const invalid = (message: string): never => {
    throw new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });
  };
  const { source, sourceId, identifier: named, ...fields } = options;
  if (identifier !== undefined && named !== undefined)
    return invalid("Supply the PCD identifier either positionally or with --identifier, only once");
  const result: Record<string, unknown> & { source_ids?: string[] } = {};
  if (source !== undefined || sourceId !== undefined) {
    const inferred = source ?? [], literal = sourceId ?? [];
    if (!Array.isArray(inferred) || !Array.isArray(literal)) return invalid("Invalid source IDs");
    const ids = [...inferred, ...literal];
    if (!ids.length || ids.length > 256 || ids.some(id => !/^[A-Za-z0-9_-]{1,64}$/u.test(id))) {
      return invalid("Supply 1 to 256 source IDs with --source or --source-id");
    }
    // Commander consumes every bare word after a variadic --source. The first
    // ID is required, but later values may be misplaced search filters.
    for (const id of inferred.slice(1)) {
      const flag = /^PCD[-_\d]/iu.test(id) ? "--identifier"
        : /^CPS[-_]?\d/iu.test(id) ? "--ref"
        : /^R[-_]\d+[-_]L\d+$/iu.test(id) ? "--device" : undefined;
      if (flag) return invalid(`Ambiguous number after --source. Use ${flag} for the filter or --source-id for a literal source ID.`);
    }
    result.source_ids = [...new Set(ids)];
  }
  const limits: Record<string, [number, number]> = {
    row_no: [1, 999], layer_count: [2, 3], offset: [0, 10_000_000], page_size: [1, 100],
  };
  for (const [option, value] of Object.entries({ identifier: identifier ?? named, ...fields })) {
    if (value === undefined) continue;
    const field = option.replace(/[A-Z]/gu, c => "_" + c.toLowerCase());
    if (typeof value !== "string" || !value.trim() || value.length > 128)
      return invalid("Invalid PCD filter " + field);
    const range = limits[field];
    if (range && (!/^\d+$/u.test(value) || Number(value) < range[0] || Number(value) > range[1]))
      return invalid("Invalid PCD filter " + field);
    result[field] = range ? Number(value) : value.trim();
  }
  return result;
}

const count = z.number().int().nonnegative();
const text = z.string();
const origin = z.object({
  source_id: text.min(1), source_name: text, index_id: text, document_id: text, filename: text,
  code: text, revision: text, revision_state: z.enum(["current", "historical", "unknown"]),
  simulated: z.boolean(), method: z.enum(["text", "ocr"]), page: count.positive(),
});
const file = origin.extend({
  fastener: text, device: text, drawings: z.array(text), references: z.record(text, text),
});
const location = z.object({
  row_no: count.positive(), outside_range: z.boolean(), raw: text, bbox: z.array(z.number()).length(4).nullable(),
});
const row = location.extend({
  layers: z.array(z.object({
    side: z.enum(["entry", "middle", "exit"]), material: text, thickness_mm: text,
  })).min(2).max(3),
  total_mm: text,
});
const response = z.object({
  indexed_documents: count, incomplete_documents: count, document_count: count, row_count: count,
  group_by: z.enum(pcdGroups), result_count: count, next_offset: count.nullable(),
  issues: z.array(z.object({ source_name: text, filename: text, rejected_rows: z.array(count) })),
  hits: z.array(z.union([
    file.extend({ rows: z.array(row).min(1) }),
    file.extend(row.shape),
    origin.extend({ ...location.shape, value: text, document_count: count, row_count: count }),
  ])).max(100),
});
export type PcdResult = z.infer<typeof response>;

export async function searchPcd(context: RuntimeContext<unknown>, filters: ReturnType<typeof pcdFilters>) {
  if (!context.connection.edition?.features.includes("pcd")) {
    throw new CliError("CONFIG_CONFLICT", "PCD search is unavailable in this edition", {
      exitCode: exitCodes.configConflict,
    });
  }
  if (context.clientOptions.apiBasePath === "/client/v1/api" && !filters.source_ids) {
    throw new CliError("INVALID_ARGUMENT", "Device sessions require --source or --source-id with a visible source ID", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  const result = response.safeParse(await searchPcdJson(context.clientOptions, filters));
  if (!result.success || result.data.group_by !== (filters.group_by ?? "document") ||
      result.data.hits.some(hit => filters.source_ids && !filters.source_ids.includes(hit.source_id))) {
    throw new CliError("INVALID_RESPONSE", "Invalid or out-of-scope PCD search result", {
      exitCode: exitCodes.internalError,
    });
  }
  return result.data;
}
