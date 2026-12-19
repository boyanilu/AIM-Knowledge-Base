import type { ResultEnvelope } from "../cli/result.js";
import { redact } from "./redaction.js";

export function renderJson<T>(result: ResultEnvelope<T>): string {
  return `${JSON.stringify(redact(result))}\n`;
}
