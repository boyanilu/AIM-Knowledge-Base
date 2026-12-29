import { randomUUID } from "node:crypto";
import type { CliErrorCode, CliErrorShape } from "../cli/errors.js";
import type { ResultEnvelope } from "../cli/result.js";
import { redact } from "./redaction.js";

// Only explicitly read-only commands may be retried, even on a transport error.
const reads = new Map<string, true | string[]>([
  ["auth", ["status"]], ["profile", ["list", "show"]],
  ["source", ["list", "get", "status"]], ["document", ["list", "get", "status"]],
  ["job", ["get", "wait"]], ["operation", ["get"]],
  ["version", true], ["doctor", true], ["capabilities", true], ["search", true], ["pcd", ["search"]],
  ["outline", true], ["grep", true], ["get-entity", true],
  ["read", true], ["read-chunk", true], ["read-image", true],
]);

function operation([command, subcommand]: readonly string[]) {
  if (command === "document" && subcommand === "upload") return "upload";
  return reads.has(command) ? command : "install";
}

function retryable([command, subcommand]: readonly string[], { code, status, problemCode }: CliErrorShape) {
  const read = reads.get(command);
  if (read !== true && !read?.includes(subcommand)) return false;
  if (code === "NETWORK_UNREACHABLE" || code === "REQUEST_TIMEOUT") return true;
  if (["strategy_disabled", "jev_not_configured", "vector_provider_lacks_lexical"].includes(problemCode ?? "")) return false;
  return (code === "RATE_LIMITED" && status === 429) || (code === "SERVICE_NOT_READY" && status === 503);
}

// Keep recovery locators and state, never raw jobs, documents or diagnostics.
function recoveryDetails(details: CliErrorShape["details"]) {
  if (!details) return;
  const fields = Object.entries(details).filter(([key, value]) =>
    ["operationKey", "operationId", "sourceId", "documentId", "jobId", "outcome", "stage"].includes(key)
      ? typeof value === "string"
      : ["submitted", "accepted", "jobFinished", "knowledgeAvailable", "restartRequired"].includes(key)
        && (typeof value === "boolean" || value === null));
  return fields.length ? Object.fromEntries(fields) : undefined;
}

function eventData(data: unknown) {
  if (Array.isArray(data)) return { items: data };
  return data && typeof data === "object" ? data : { value: data };
}

const legacyCodes: Partial<Record<CliErrorCode, string>> = {
  EXTERNAL_DEPENDENCY_MISSING: "DEPENDENCY_MISSING",
  SERVICE_NOT_READY: "PLATFORM_UNAVAILABLE",
  RESOURCE_NOT_FOUND: "DOCUMENT_NOT_FOUND",
  DOCUMENT_NOT_READY: "PROCESSING_FAILED",
};

export function renderNdjson(args: readonly string[], result: ResultEnvelope<unknown>): string {
  const event = {
    schema: "aimkb.skill.ndjson.v1",
    operation: operation(args),
    operation_id: "cli-" + randomUUID(),
    timestamp: new Date().toISOString(),
    ...(result.ok
      ? { event: "completed", data: eventData(result.data) }
      : {
          event: "failed",
          error: {
            code: legacyCodes[result.error.code] ?? result.error.code,
            message: result.error.message,
            retryable: retryable(args, result.error),
            status: result.error.status,
            problemCode: result.error.problemCode,
            retryAfter: result.error.retryAfter,
            hint: result.error.hint,
            details: recoveryDetails(result.error.details),
          },
        }),
  };
  return JSON.stringify(redact(event)) + "\n";
}
