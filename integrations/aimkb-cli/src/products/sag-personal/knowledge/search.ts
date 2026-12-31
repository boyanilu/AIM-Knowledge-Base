import { normalizeApiBasePath, normalizeSagOrigin } from "@zleap-ai/sag-sdk/personal";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { isRecord } from "../../../shared/output/human.js";
import type { RuntimeContext } from "../runtime-context.js";
import { SagClient, type SagClientOptions, type SearchInput } from "./client.js";
import { sectionEvidenceRef } from "./evidence-ref.js";

const searchStrategies = ["vector", "multi", "multi_es_fast", "multi_jev"] as const;
export const MAX_SEARCH_TOP_K = 50;
export type SearchStrategy = (typeof searchStrategies)[number];
type ExtendedStrategy = Exclude<SearchStrategy, SearchInput["strategy"]>;
type SearchContext = RuntimeContext<Pick<SagClient, "search" | "capabilities">>;

export function editionSearchStrategies(edition: SearchContext["connection"]["edition"]) {
  return searchStrategies.filter(strategy => strategy !== "multi_jev" || !edition || edition.features.includes("jev"));
}

export interface SearchOptions {
  sourceIds?: string[];
  topK?: number;
  strategy?: SearchStrategy;
}

export function parseSearchTopK(value: string): number {
  const number = Number(value);
  if (!/^\d+$/u.test(value.trim()) || number < 1 || number > MAX_SEARCH_TOP_K) {
    throw new CliError("INVALID_ARGUMENT", `top-k must be an integer between 1 and ${MAX_SEARCH_TOP_K}`, {
      exitCode: exitCodes.invalidArgument,
    });
  }
  return number;
}

// Never pass arbitrary diagnostic text from the capabilities endpoint to an agent.
export function disabledMessage(reason: string | null) {
  switch (reason) {
    case "jev_not_configured": return "JEV is not configured";
    case "vector_provider_lacks_lexical": return "The vector store lacks BM25 lexical search";
    default: return null;
  }
}

function disabledStrategy(strategy: ExtendedStrategy, reason: string | null, status?: number) {
  const explanation = disabledMessage(reason);
  return new CliError("SERVICE_NOT_READY",
    "Search strategy " + strategy + " is disabled" + (explanation ? ". " + explanation : ""), {
      exitCode: exitCodes.serviceNotReady,
      problemCode: explanation && reason ? reason : "strategy_disabled",
      details: { strategy },
      ...(status !== undefined ? { status } : {}),
    });
}

async function checkStrategy(context: SearchContext, strategy: ExtendedStrategy) {
  // client-v1 allows search, but no /system routes. A missing declaration on
  // older servers also leaves the requested strategy for POST /search to decide.
  const { apiBasePath, token } = context.clientOptions;
  if (!token || apiBasePath?.endsWith("/client/v1/api")) return;
  let disabled: unknown;
  try {
    disabled = (await context.client.capabilities()).search_strategies_disabled;
  } catch (error) {
    if (error instanceof CliError && [404, 405, 501].includes(error.metadata.status ?? 0)) return;
    throw error;
  }
  if (!isRecord(disabled) || !Object.hasOwn(disabled, strategy)) return;
  const entry = disabled[strategy];
  if (isRecord(entry)) {
    throw disabledStrategy(strategy, typeof entry.reason === "string" ? entry.reason : null);
  }
}

// SDK 0.3.0 rejects extended strategies and counts UTF-16 units. Adapt
// these fields only on the verified search endpoint. The SDK still supplies
// credentials, normalizes scope and top-k, and validates the response.
function searchClient(options: SagClientOptions, query: string, strategy?: ExtendedStrategy) {
  const endpoint = normalizeSagOrigin(options.origin) + normalizeApiBasePath(options.apiBasePath) + "/search";
  const send = options.fetchImplementation ?? fetch;
  return new SagClient({
    ...options,
    fetchImplementation(url, init) {
      if (String(url) !== endpoint || init?.method !== "POST" || typeof init.body !== "string") {
        throw new Error("Unexpected SDK search request");
      }
      const body: unknown = JSON.parse(init.body);
      if (!isRecord(body) || body.save_exploration !== false || (strategy && "strategy" in body)) {
        throw new Error("Unexpected SDK search payload");
      }
      return send(url, { ...init, body: JSON.stringify({ ...body, query, ...(strategy ? { strategy } : {}) }) });
    },
  });
}

async function requestSearch(
  context: SearchContext,
  query: string,
  options: SearchOptions,
) {
  const { strategy } = options;
  const normalized = query.trim();
  const length = Array.from(normalized).length;
  if (!length || length > 4000) {
    throw new CliError("INVALID_ARGUMENT", length ? "Query must not exceed 4000 characters" : "Query is required", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  const adaptLength = normalized.length > 4000;
  const input: SearchInput = {
    // One UTF-16 unit per code point for SDK validation only. searchClient
    // always sends the full original text, including supplementary code points.
    query: adaptLength ? normalized.replace(/[\u{10000}-\u{10ffff}]/gu, "?") : normalized,
    ...(options.sourceIds ? { source_ids: options.sourceIds } : {}),
    ...(options.topK !== undefined ? { top_k: options.topK } : {}),
    save_exploration: false,
  };
  const extended = strategy === "multi_es_fast" || strategy === "multi_jev";
  if (extended) {
    await checkStrategy(context, strategy);
  } else if (strategy !== undefined) {
    input.strategy = strategy;
  }
  const client = extended || adaptLength
    ? searchClient(context.clientOptions, normalized, extended ? strategy : undefined)
    : context.client;
  try {
    return await client.search(input);
  } catch (error) {
    if (!(error instanceof CliError)) throw error;
    const { status, problemCode } = error.metadata;
    if (status === 422 && problemCode === "too_many_search_sources") {
      throw new CliError("INVALID_ARGUMENT", "Too many sources for a single search", {
        exitCode: exitCodes.invalidArgument, ...error.metadata,
        hint: "Specify fewer source IDs with --source.",
      });
    }
    // The server may disable a capability after discovery, or not expose it.
    if (extended && status === 400 && problemCode && disabledMessage(problemCode)) {
      throw disabledStrategy(strategy, problemCode, status);
    }
    throw error;
  }
}

export async function searchKnowledge(context: SearchContext, query: string, options: SearchOptions = {}) {
  const result = await requestSearch(context, query, options);
  const isCredential = (id: string | null | undefined) =>
    !!id && (id === context.token || context.clientOptions.diagnosticCredentials?.has(id));
  return {
    ...result,
    // The SDK passes through extra fields. Never trust a supplied locator
    // or infer either ID from the request scope or a neighbouring section.
    sections: result.sections.map(({ evidence_ref: _untrusted, ...section }) => {
      const { source_id, chunk_id } = section;
      if (isCredential(source_id) || isCredential(chunk_id)) return section;
      const ref = sectionEvidenceRef(source_id, chunk_id);
      return ref ? { ...section, evidence_ref: ref } : section;
    }),
  };
}
